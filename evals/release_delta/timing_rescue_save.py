#!/usr/bin/env python3
"""Release-delta eval (wall clock): cost of the rescue state save path, two source trees.

What it measures
    What crash-safe rescue costs per rescued request, in a tree that has it
    (for example v1.3.0: atomic rescue.json with fsync and a directory fsync, a
    last-good copy, a single-writer lock, a durable blob archive written before
    the stub) against a tree that does not (for example v1.2.2: plain
    write_bytes plus replace). Fourteen cells, each timed in-process around the
    one real call, in ms:
      epoch_first_N      RescueState.maybe_rescue opening epoch 1 over a fresh
                         state: plan, archive N blobs, save, build the stubbed body
      epoch_second_N     the same call opening epoch 2 on a longer transcript
                         (N more blocks; rescue.json and last-good already exist)
      steady_below_N     in-epoch request at 50% window, re-applying N frozen
                         elisions, no plan, no save
      steady_above_N     the same at 95% window, so the planner also runs and
                         finds nothing new, no save
      save_repeat_N      RescueState._save alone, prior rescue.json present
      save_first_50      RescueState._save with no files on disk (the unlink is
                         untimed)
      blob_persist_16k   rescue._persist_elided_bytes for one new 16 KB blob in
                         a new elided/ dir
      construct_empty / construct_existing_50
                         RescueState() on an empty dir / on a 50-ordinal state
                         (once per proxy start, not per request)
    with N in {5, 50}. The first steady call after the epoch is the primary row;
    a second consecutive call in the same state is added as an extra row
    "<cell> (second call)". The body has N + keep_recent alternating assistant
    tool_use (Bash, distinct command) and user tool_result (16 KB of seeded
    random words) messages, so exactly N blocks are elided; the worker checks
    the returned block count and the rows carry a `correct` flag.

Real code driven per tree
    ctx.rescue.RescueState (maybe_rescue, _save, construction) and
    ctx.rescue._persist_elided_bytes, in one long-lived worker process per arm
    with PYTHONPATH=<that tree's src>, PATH=<dir of sys.executable>:$PATH,
    PYTHONDONTWRITEBYTECODE=1, CTX_SEARCH_ENGINE=python, CTX_MAP_ENGINE=builtin,
    CTX_CODE_ENGINE=ast and a fresh temp CTX_STATE_HOME and HOME per arm. The
    state dir is laid out like `ctx wrap` (the workspace's ledger directory,
    named by ctx.sessiondir inside the arm process, then `proxy`) on the temp
    dir's real filesystem, rebuilt for every sample; construction mirrors the
    proxy (RescueState(state_dir, 80.0), no workspace id, so blobs are
    file-backed with no CAS store). Each worker asserts that ctx.__file__ and
    ctx.rescue.__file__ lie under its --src; the parent re-checks and records
    them. The parent process is stdlib-only and never imports ctx.

How to run
    git worktree add /path/to/base v1.2.2
    git worktree add /path/to/head v1.3.0
    python evals/release_delta/timing_rescue_save.py \\
        --base-src /path/to/base/src --head-src /path/to/head/src \\
        --out-dir /path/to/out [--samples N] [--warmups N]
    Writes <out-dir>/timing_rescue_save/{base,head}.json (raw per-sample ns),
    <out-dir>/timing_rescue_save/summary.json, and prints the rows. Defaults: 40
    timed samples and 3 discarded warm-ups per cell per arm; seed 1000 + sample
    index, the same for both arms. The arms alternate who goes first every
    sample. Run it alone on a quiet machine: it waits (at most 3 minutes, 10 s
    steps) for the 1-minute load average to fall to 1.5 first; the full run
    takes about 1.5 minutes.

    Verdict rule (one rule for every row): noise_floor = max over the two arms
    of |median(first half of that arm's samples) - median(second half)|;
    'slower' or 'faster' only if |median(head) - median(base)| > 2 * noise_floor,
    else 'within noise'.

Limits
    fsync is cheap on a virtual disk and costly on a physical SSD, HDD or
    network disk, so the fsync-bearing epoch and save rows do not transfer in
    magnitude; the steady rows (no fsync, no save) transfer better. Only the
    file-backed path is measured, on synthetic 16 KB random-word blocks, and
    the timings are in-process, not end-to-end proxy latency. Blobs just
    written are in the page cache when re-verified, and a first-half/second-half
    floor only sees drift, so cells within a factor of two of the bar can flip
    between runs.
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import platform
import random
import select
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

NAME = "timing_rescue_save"
SEED_BASE = 1000
WARMUP = 3
SAMPLES = 40
LOAD_LIMIT = 1.5
LOAD_WAIT_MAX_S = 180
LOAD_STEP_S = 10
CALL_TIMEOUT_S = 120
BLOCK = 16 * 1024
WINDOW_PCT_THRESHOLD = 80.0
WINDOW_PCT_ABOVE = 95.0
WINDOW_PCT_BELOW = 50.0

CELLS = [  # (cell, n)
    ("epoch_first", 5), ("epoch_first", 50),
    ("epoch_second", 5), ("epoch_second", 50),
    ("steady_below", 5), ("steady_below", 50),
    ("steady_above", 5), ("steady_above", 50),
    ("save_repeat", 5), ("save_repeat", 50),
    ("save_first", 50),
    ("blob_persist_16k", 1),
    ("construct_empty", 0), ("construct_existing", 50),
]
DESC = {
    "epoch_first": "opens epoch 1, elides {n}x16KB, fresh state",
    "epoch_second": "epoch 2 elides {n} more; last-good and rescue.json already exist",
    "steady_below": "in-epoch request, window 50%, re-applies {n} elisions, no save",
    "steady_above": "in-epoch, window 95%, planner runs, nothing new, no save",
    "save_repeat": "RescueState._save alone, prior rescue.json present, {n} ordinals",
    "save_first": "_save with no files on disk, so no last-good step, {n} ordinals",
    "blob_persist_16k": "_persist_elided_bytes, one new 16 KB blob, new elided/ dir",
    "construct_empty": "RescueState() on an empty dir",
    "construct_existing": "RescueState() loading an existing {n}-ordinal state",
}
WORDS = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota", "kappa", "lambda", "mu",
         "omega", "sigma", "tau", "path", "file", "error", "line", "value", "trace", "result"]


def cell_key(cell: str, n: int) -> str:
    return f"{cell}_{n}"


def row_name(cell: str, n: int, second: bool = False) -> str:
    key = cell if cell in ("blob_persist_16k", "construct_empty") else cell_key(cell, n)
    s = f"{key} ({DESC[cell].format(n=n)}"
    return s + (", second consecutive call)" if second else ")")


# --------------------------------------------------------------------------- worker


def worker_main(a) -> None:
    src = os.path.realpath(a.src)
    import ctx
    assert os.path.realpath(ctx.__file__).startswith(src + os.sep), (ctx.__file__, src)
    from ctx import rescue as R
    from ctx import sessiondir
    assert os.path.realpath(R.__file__).startswith(src + os.sep), (R.__file__, src)

    def make_text(rng, tag):
        lines, size, i = [], 0, 0
        while size < BLOCK:
            ln = f"{tag}:{i:05d} " + " ".join(rng.choice(WORDS) for _ in range(9)) + f" {rng.randrange(10**8)}"
            lines.append(ln)
            size += len(ln) + 1
            i += 1
        return "\n".join(lines)[:BLOCK]

    def build_body(n_results, seed, tag="b"):
        """Alternating assistant tool_use(Bash, distinct cmd) / user tool_result(16 KB)."""
        rng = random.Random(seed)
        msgs = [{"role": "user", "content": "start"}]
        for i in range(n_results):
            tid = f"toolu_{tag}{i:04d}"
            msgs.append({"role": "assistant", "content": [
                {"type": "text", "text": f"step {i}"},
                {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": f"run-{tag}-{i}"}}]})
            msgs.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid, "content": make_text(rng, f"{tag}{i}")}]})
        msgs.append({"role": "assistant", "content": "ok"})
        return json.dumps({"model": "x", "messages": msgs}).encode()

    def fresh_state_dir(ws: Path) -> Path:
        if ws.exists():
            shutil.rmtree(ws)
        ws.mkdir(parents=True)
        d = Path(sessiondir.session_reads_dir(str(ws), "proxy"))   # <ws>/<ledger dir>/proxy, as under ctx wrap
        assert d.parent.parent == ws, (d, ws)
        d.parent.mkdir(parents=True)
        return d

    def tm(fn):
        gc.collect()
        t0 = time.perf_counter_ns()
        r = fn()
        return time.perf_counter_ns() - t0, r

    K = R.DEFAULT_KEEP_RECENT
    thr = WINDOW_PCT_THRESHOLD

    def close(st):
        try:
            getattr(st, "close", lambda: None)()
        except Exception:
            pass

    def sample(cmd):
        cell, n, seed = cmd["cell"], cmd["n"], cmd["seed"]
        ws = Path(a.root) / cell_key(cell, n)
        sd = fresh_state_dir(ws)
        out = {}
        try:
            if cell == "construct_empty":
                ns, st = tm(lambda: R.RescueState(sd, thr))
                out["ns"] = ns
                close(st)
            elif cell == "blob_persist_16k":
                raw = make_text(random.Random(seed), "blob").encode()
                sha = hashlib.sha256(raw).hexdigest()
                ed = sd / "elided"
                ns, _ = tm(lambda: R._persist_elided_bytes(ed, sha, "txt", raw))
                out["ns"] = ns
                assert (ed / f"{sha}.txt").read_bytes() == raw
            else:
                body1 = build_body(n + K, seed)
                st = R.RescueState(sd, thr)
                if cell == "epoch_first":
                    ns, (b, k) = tm(lambda: st.maybe_rescue(body1, WINDOW_PCT_ABOVE))
                    out.update(ns=ns, k=k, ok=(k == n))
                elif cell == "epoch_second":
                    b, k = st.maybe_rescue(body1, WINDOW_PCT_ABOVE)
                    assert k == n, k
                    body2 = build_body(2 * n + K, seed)
                    ns, (b, k) = tm(lambda: st.maybe_rescue(body2, WINDOW_PCT_ABOVE))
                    out.update(ns=ns, k=k, ok=(k == 2 * n))
                elif cell in ("steady_below", "steady_above"):
                    b, k = st.maybe_rescue(body1, WINDOW_PCT_ABOVE)
                    assert k == n, k
                    wp = WINDOW_PCT_BELOW if cell == "steady_below" else WINDOW_PCT_ABOVE
                    ns, (b, k) = tm(lambda: st.maybe_rescue(body1, wp))
                    out.update(ns=ns, k=k, ok=(k == n))
                    # second steady call in the same state (page cache and dentries hot)
                    ns2, (b, k2) = tm(lambda: st.maybe_rescue(body1, wp))
                    out.update(ns2=ns2, ok=out["ok"] and k2 == n)
                elif cell in ("save_repeat", "save_first"):
                    b, k = st.maybe_rescue(body1, WINDOW_PCT_ABOVE)
                    assert k == n, k
                    if cell == "save_first":
                        for p in (st._path, getattr(st, "_last_good_path", None)):
                            if p is not None and Path(p).exists():
                                Path(p).unlink()
                    ns, _ = tm(st._save)
                    out.update(ns=ns, ok=True, size=st._path.stat().st_size, files=sorted(os.listdir(sd)))
                elif cell == "construct_existing":
                    b, k = st.maybe_rescue(body1, WINDOW_PCT_ABOVE)
                    assert k == n, k
                    close(st)
                    del st
                    gc.collect()
                    ns, st2 = tm(lambda: R.RescueState(sd, thr))
                    out.update(ns=ns, ok=len(st2._elide) == n)
                    close(st2)
                else:
                    raise SystemExit("unknown cell " + cell)
                if "st" in locals():
                    close(st)
        finally:
            shutil.rmtree(ws, ignore_errors=True)
        return out

    print(json.dumps({"ready": True, "ctx_file": ctx.__file__, "rescue_file": R.__file__,
                      "version": getattr(ctx, "__version__", None), "keep_recent": K,
                      "state_dir_layout": os.path.relpath(
                          sessiondir.session_reads_dir(str(Path(a.root) / "x"), "proxy"), str(Path(a.root) / "x"))}),
          flush=True)
    for line in sys.stdin:
        cmd = json.loads(line)
        if cmd.get("op") == "quit":
            break
        try:
            res = sample(cmd)
        except Exception:
            import traceback
            res = {"error": traceback.format_exc()}
        print(json.dumps(res), flush=True)


# --------------------------------------------------------------------------- stats


def med(xs):
    return statistics.median(xs)


def pct(xs, p):
    s = sorted(xs)
    k = (len(s) - 1) * p / 100
    f = int(k)
    c = min(f + 1, len(s) - 1)
    return s[f] + (s[c] - s[f]) * (k - f)


def half_floor(xs) -> float:
    k = len(xs) // 2
    return abs(med(xs[:k]) - med(xs[k:2 * k]))


def timing_row(name: str, base_ns: list, head_ns: list, correct: bool, label: str = "interleaved") -> dict:
    """One rule for every row (see module docstring); samples are in time order."""
    mb, mh = med(base_ns), med(head_ns)
    floor = max(half_floor(base_ns), half_floor(head_ns))
    delta = mh - mb
    if abs(delta) > 2 * floor:
        verdict = "slower" if delta > 0 else "faster"
    else:
        verdict = "within noise"
    ms = 1e6
    return {
        "name": name, "unit": "ms per call",
        "base_median": round(mb / ms, 3), "base_p90": round(pct(base_ns, 90) / ms, 3),
        "head_median": round(mh / ms, 3), "head_p90": round(pct(head_ns, 90) / ms, 3),
        "delta_ms": round(delta / ms, 3),
        "delta_pct": round(100.0 * delta / mb, 2) if mb else None,
        "noise_floor": round(floor / ms, 3),
        "verdict": verdict,
        "samples": f"{len(base_ns)} per arm, {label}",
        "correct": correct,
    }


def print_table(rows: list) -> None:
    hdr = ("row", "base med", "base p90", "head med", "head p90", "delta ms", "delta %", "floor", "verdict", "n")
    body = [(r["name"].split(" (")[0] + (" (2nd)" if "second consecutive" in r["name"] else ""),
             f"{r['base_median']:.3f}", f"{r['base_p90']:.3f}", f"{r['head_median']:.3f}",
             f"{r['head_p90']:.3f}", f"{r['delta_ms']:+.3f}", f"{r['delta_pct']:+.1f}", f"{r['noise_floor']:.3f}",
             r["verdict"], r["samples"].split(" ")[0]) for r in rows]
    w = [max(len(h), *(len(b[i]) for b in body)) for i, h in enumerate(hdr)]
    for ln in [hdr, *body]:
        print("  ".join(c.ljust(w[i]) if i in (0, 8) else c.rjust(w[i]) for i, c in enumerate(ln)))


# --------------------------------------------------------------------------- arms


def loadavg() -> list:
    try:
        return [round(x, 2) for x in os.getloadavg()]
    except OSError:
        return [0.0, 0.0, 0.0]


def wait_for_quiet(log: list) -> None:
    la = loadavg()
    log.append({"t": round(time.time(), 1), "loadavg": la, "waited": False})
    waited = 0
    while la[0] > LOAD_LIMIT and waited < LOAD_WAIT_MAX_S:
        time.sleep(LOAD_STEP_S)
        waited += LOAD_STEP_S
        la = loadavg()
        log.append({"t": round(time.time(), 1), "loadavg": la, "waited": True})


class Arm:
    def __init__(self, name, src, root, state, home, token):
        self.name, self.src = name, src
        env = dict(os.environ)
        env.update({
            "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", os.defpath),
            "PYTHONPATH": src, "PYTHONDONTWRITEBYTECODE": "1",
            "CTX_SEARCH_ENGINE": "python", "CTX_MAP_ENGINE": "builtin", "CTX_CODE_ENGINE": "ast",
            "CTX_STATE_HOME": state, "HOME": home,
        })
        for k in ("CTX_PRIVATE_LEDGERS_ALL", "CTX_PRIVATE_LEDGER_PREFIXES"):
            env.pop(k, None)
        self.p = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--worker", "--arm", name, "--src", src,
             "--root", root, "--token", token],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env, cwd=root)
        self.ready = json.loads(self._readline())
        f = os.path.realpath(self.ready["ctx_file"])
        assert f.startswith(os.path.realpath(src) + os.sep), (self.ready, src)

    def _readline(self) -> str:
        r, _, _ = select.select([self.p.stdout], [], [], CALL_TIMEOUT_S)
        if not r:
            self.p.kill()
            raise RuntimeError(f"worker {self.name} gave no answer within {CALL_TIMEOUT_S}s")
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError(f"worker {self.name} exited (code {self.p.poll()})")
        return line

    def run(self, cmd: dict) -> dict:
        self.p.stdin.write(json.dumps(cmd) + "\n")
        self.p.stdin.flush()
        r = json.loads(self._readline())
        if "error" in r:
            raise RuntimeError(f"worker {self.name} failed on {cmd}:\n{r['error']}")
        return r

    def close(self):
        try:
            self.p.stdin.write(json.dumps({"op": "quit"}) + "\n")
            self.p.stdin.flush()
            self.p.wait(timeout=20)
        except Exception:
            self.p.kill()
            try:
                self.p.wait(timeout=10)
            except Exception:
                pass


def kill_by_token(token: str) -> None:
    """Kill any process whose command line carries this run's unique token."""
    me = os.getpid()
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return
    for pid in pids:
        if pid == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                if token.encode() in fh.read():
                    os.kill(pid, signal.SIGKILL)
        except (OSError, ValueError):
            pass


def tool_path(name: str) -> str | None:
    p = shutil.which(name)
    return os.path.realpath(p) if p else None


def environment(git: str | None, stat: str | None, probe_dir: str, load_before, load_after) -> dict:
    def out(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    return {
        "python": sys.version.split()[0], "git": out([git, "--version"]) if git else None,
        "cpu_count": os.cpu_count(), "platform": platform.platform(),
        "temp_dir_fs_type": out([stat, "-f", "-c", "%T", probe_dir]) if stat else None,
        "loadavg_before": load_before, "loadavg_after": load_after,
    }


# --------------------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description="Wall-clock cost of the rescue state save path: base tree vs head tree.")
    ap.add_argument("--base-src", help="src dir of the base tree (contains ctx/)")
    ap.add_argument("--head-src", help="src dir of the head tree (contains ctx/)")
    ap.add_argument("--out-dir")
    ap.add_argument("--samples", type=int, default=SAMPLES, help=f"timed samples per cell per arm (default {SAMPLES})")
    ap.add_argument("--warmups", type=int, default=WARMUP, help=f"discarded warm-ups per cell per arm (default {WARMUP})")
    ap.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--arm", help=argparse.SUPPRESS)
    ap.add_argument("--src", help=argparse.SUPPRESS)
    ap.add_argument("--root", help=argparse.SUPPRESS)
    ap.add_argument("--token", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.worker:
        worker_main(a)
        return 0
    if not (a.base_src and a.head_src and a.out_dir):
        ap.error("--base-src, --head-src and --out-dir are required")
    if a.samples < 4 or a.warmups < 0:
        ap.error("--samples must be >= 4 and --warmups >= 0")

    git = tool_path("git")
    stat = tool_path("stat")
    srcs = {"base": os.path.realpath(a.base_src), "head": os.path.realpath(a.head_src)}
    for k, s in srcs.items():
        if not os.path.isfile(os.path.join(s, "ctx", "__init__.py")):
            ap.error(f"--{k}-src {s} has no ctx/__init__.py")
    out_dir = os.path.join(os.path.realpath(a.out_dir), NAME)
    os.makedirs(out_dir, exist_ok=True)

    token = "ctxrescuesave" + uuid.uuid4().hex
    work = tempfile.mkdtemp(prefix="ctx-timing-rescue-")
    load_log: list = []
    arms: dict = {}
    res: dict = {}
    try:
        wait_for_quiet(load_log)
        load_before = loadavg()
        cfg = {}
        for name, src in srcs.items():
            root = os.path.join(work, name)
            home = os.path.join(work, f"home-{name}")
            state = os.path.join(work, f"statehome-{name}")
            for d in (root, home, state):
                os.makedirs(d)
            cfg[name] = (src, root, state, home)
        arms = {n: Arm(n, s, r, st, h, token) for n, (s, r, st, h) in cfg.items()}
        ctx_files = {n: arms[n].ready["ctx_file"] for n in arms}
        for n in arms:
            assert os.path.realpath(ctx_files[n]).startswith(srcs[n] + os.sep), (n, ctx_files[n], srcs[n])
            assert os.path.realpath(arms[n].ready["rescue_file"]).startswith(srcs[n] + os.sep)

        for cell, n in CELLS:
            key = cell_key(cell, n)
            data = {"base": [], "head": [], "base_ns2": [], "head_ns2": []}
            ok = True
            for i in range(-a.warmups, a.samples):
                seed = SEED_BASE + i                       # same seed for both arms -> identical input
                order = ("base", "head") if i % 2 == 0 else ("head", "base")   # alternate who goes first
                for arm in order:
                    r = arms[arm].run(dict(cell=cell, n=n, seed=seed))
                    if "ok" in r and not r["ok"]:
                        ok = False
                    if i >= 0:
                        data[arm].append(r["ns"])
                        if "ns2" in r:
                            data[arm + "_ns2"].append(r["ns2"])
            res[key] = dict(cell=cell, n=n, correct=ok, **data)
            print(f"{key}: base_med_ms={med(data['base']) / 1e6:.3f} head_med_ms={med(data['head']) / 1e6:.3f}",
                  flush=True)
        load_after = loadavg()
        versions = {n: arms[n].ready["version"] for n in arms}
        keep_recent = {n: arms[n].ready["keep_recent"] for n in arms}
        layouts = {n: arms[n].ready["state_dir_layout"] for n in arms}
        env_info = environment(git, stat, work, load_before, load_after)
        env_info["load_log"] = load_log
    finally:
        for ar in arms.values():
            ar.close()
        kill_by_token(token)
        shutil.rmtree(work, ignore_errors=True)

    rows = []
    for key, d in res.items():
        rows.append(timing_row(row_name(d["cell"], d["n"]), d["base"], d["head"], d["correct"]))
        if d["base_ns2"]:
            rows.append(timing_row(row_name(d["cell"], d["n"], second=True), d["base_ns2"], d["head_ns2"],
                                   d["correct"], label="interleaved, second call in the same state"))
    for n_ in ("base", "head"):
        Path(out_dir, f"{n_}.json").write_text(json.dumps(
            {"arm": n_, "ctx_file": ctx_files[n_], "version": versions[n_],
             "cells": {k: {"cell": d["cell"], "n": d["n"], "correct": d["correct"], "ns": d[n_],
                           "ns_second_call": d[n_ + "_ns2"]} for k, d in res.items()}}, indent=1))
    summary = {
        "probe": NAME,
        "rows": rows,
        "ctx_files": ctx_files,
        "environment": env_info,
        "inputs": {
            "seeds": f"{SEED_BASE} + sample index, same for both arms",
            "cells": [{"cell": c, "n": n} for c, n in CELLS],
            "samples_per_cell_per_arm": a.samples, "warmups_per_cell_per_arm": a.warmups,
            "block_bytes": BLOCK, "keep_recent": keep_recent,
            "window_pct": {"threshold": WINDOW_PCT_THRESHOLD, "above": WINDOW_PCT_ABOVE, "below": WINDOW_PCT_BELOW},
            "state_dir_layout": layouts, "ctx_versions_reported": versions,
            "all_cells_correct": all(d["correct"] for d in res.values()),
        },
    }
    Path(out_dir, "summary.json").write_text(json.dumps(summary, indent=1))
    print()
    print_table(rows)
    print(f"\nctx_files: {json.dumps(ctx_files)}")
    print(f"summary: {os.path.join(out_dir, 'summary.json')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
