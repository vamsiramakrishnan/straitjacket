#!/usr/bin/env python3
"""Release-delta eval (wall clock): cost of the rescue state save path, two source trees.

What it measures
    What crash-safe rescue costs per rescued request, in a tree that has it
    (for example v1.3.0: atomic rescue.json with fsync and a directory fsync, a
    last-good copy, a single-writer lock, a durable blob archive written before
    the stub) against a tree that does not (for example v1.2.2: plain
    write_text of JSON plus os.replace, with errors swallowed). Sixteen cells, each timed in-process around the
    one real call, in ms:
      epoch_first_N      RescueState.maybe_rescue opening epoch 1 over a fresh
                         state: plan, archive N blobs, save, build the stubbed body
      epoch_second_N     the same call opening epoch 2 on a longer transcript
                         (N more blocks; rescue.json and last-good already exist)
      steady_below_N     in-epoch request at 50% window, re-applying N frozen
                         elisions, no plan, no save
      steady_above_N     the same at 95% window, so the planner also runs and
                         finds nothing new, no save
      steady_settled_N   steady_below_N, but timed 0.25 s and one request
                         after the epoch: a tree that memoizes checked blobs
                         by file identity (the fix after 1.3.0) trusts them only once their
                         timestamps have settled, so the rows above show its
                         first requests after an epoch and this one the rest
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
    with a clean environment (see "Arm environment"). The
    state dir is laid out like `ctx wrap` (the workspace's ledger directory,
    named by ctx.sessiondir inside the arm process, then `proxy`) on the temp
    dir's real filesystem, rebuilt for every sample; construction mirrors the
    proxy (RescueState(state_dir, 80.0), no workspace id, so blobs are
    file-backed with no CAS store). Each worker checks that ctx.__file__ and
    ctx.rescue.__file__ lie under its --src; the parent re-checks and records
    ctx.__file__ relative to the src. The parent process is stdlib-only and never imports ctx.

Arm environment
    Each worker starts from os.environ with every key beginning CTX_, PYTHON,
    XDG_ or GIT_ removed, then gets: PATH (dirname(sys.executable) prepended
    when non-empty), PYTHONPATH=<arm src>, PYTHONDONTWRITEBYTECODE=1,
    CTX_SEARCH_ENGINE=python, CTX_MAP_ENGINE=builtin, CTX_CODE_ENGINE=ast, and
    a fresh temp CTX_STATE_HOME, HOME and XDG_{CONFIG,CACHE,DATA,STATE}_HOME per
    arm. Nothing else is added. Workers run `python -P`, so the script's own
    directory is not put on sys.path.

How to run
    Launch it with a Python 3.11+ that has ctx's dependencies installed in its
    own site-packages (a virtualenv): the arms reuse sys.executable, but drop
    PYTHON* variables and get a fresh HOME, so packages reachable only through
    PYTHONPATH or a pip --user install are not visible to them. Linux only (arm identity and process cleanup
    rely on POSIX process groups; load gating reads os.getloadavg). From the
    repo root:
        git fetch --tags origin
        git worktree add ../sj-v1.2.2 v1.2.2
        git worktree add ../sj-v1.3.0 v1.3.0
        python evals/release_delta/timing_rescue_save.py \\
            --base-src ../sj-v1.2.2/src --head-src ../sj-v1.3.0/src \\
            --out-dir <dir> [--samples N] [--warmups N]
    Writes <out-dir>/timing_rescue_save/{base,head}.json (raw per-sample ns),
    <out-dir>/timing_rescue_save/summary.json (no absolute paths: ctx files are
    recorded relative to each arm's src, with each arm's ctx.__version__), and
    prints the rows. Defaults: 40 timed samples and 3 discarded warm-ups per
    cell per arm; seed 1000 + sample index, the same for both arms. The arms
    alternate who goes first every sample. Run it alone on a quiet machine: it
    waits (at most 3 minutes, 10 s steps) for the 1-minute load average to
    fall to 1.5 first and records, and warns, if it did not. It refuses to run
    if both --src dirs are the same and warns if both trees report the same
    ctx.__version__.

    Verdict rule (one rule for every row): for each arm, take the median of
    the first half of its samples minus the median of the second half, and the
    median of the even-index samples minus the median of the odd-index
    samples; noise_floor = the maximum of those four absolute values over both
    arms. 'slower' or 'faster' only if |median(head) - median(base)| >
    2 * noise_floor, else 'within noise'. Samples are paired by round (same
    seed, same input), so each row also carries paired_median_delta (median of
    head_i - base_i) and frac_pairs_head_slower.

Limits
    fsync is cheap on a virtual disk and costly on a physical SSD, HDD or
    network disk, so the fsync-bearing epoch and save rows do not transfer in
    magnitude; the steady rows (no fsync, no save) transfer better. Only the
    file-backed path is measured, on synthetic 16 KB random-word blocks, and
    the timings are in-process, not end-to-end proxy latency. Blobs just
    written are in the page cache when re-verified, and the noise floor only sees
    drift and parity effects, so cells within a factor of two of the bar can
    flip between runs.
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
from pathlib import Path

NAME = "timing_rescue_save"
SEED_BASE = 1000
WARMUP = 3
SAMPLES = 40
LOAD_LIMIT = 1.5
LOAD_WAIT_MAX_S = 180
LOAD_STEP_S = 10
CALL_TIMEOUT_S = 120
ENV_DROP_PREFIXES = ("CTX_", "PYTHON", "XDG_", "GIT_")
BLOCK = 16 * 1024
WINDOW_PCT_THRESHOLD = 80.0
WINDOW_PCT_ABOVE = 95.0
WINDOW_PCT_BELOW = 50.0
SETTLE_S = 0.25  # past the 50 ms settle margin rescue.py uses for sub-second timestamps

CELLS = [  # (cell, n)
    ("epoch_first", 5), ("epoch_first", 50),
    ("epoch_second", 5), ("epoch_second", 50),
    ("steady_below", 5), ("steady_below", 50),
    ("steady_above", 5), ("steady_above", 50),
    ("steady_settled", 5), ("steady_settled", 50),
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
    "steady_settled": "as steady_below, timed 0.25 s and one request after the epoch",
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
    if not Path(os.path.realpath(ctx.__file__)).is_relative_to(src):
        raise RuntimeError(f"ctx imported from {ctx.__file__}, not under {src}")
    from ctx import rescue as R
    from ctx import sessiondir
    if not Path(os.path.realpath(R.__file__)).is_relative_to(src):
        raise RuntimeError(f"ctx.rescue imported from {R.__file__}, not under {src}")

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
        if d.parent.parent != ws:
            raise RuntimeError(f"state dir {d} is not <workspace>/<ledger dir>/proxy under {ws}")
        d.parent.mkdir(parents=True)
        return d

    def require(cond, msg):
        if not cond:
            raise RuntimeError(msg)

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

    def _frozen(st):
        # The frozen tool_result set: block ids in trees after 1.3.2, positions before.
        ids = getattr(st, "_elide_ids", None)
        return ids if ids is not None else st._elide

    def sample(cmd):
        cell, n, seed = cmd["cell"], cmd["n"], cmd["seed"]
        ws = Path(a.root) / cell_key(cell, n)
        sd = fresh_state_dir(ws)
        out = {}
        st = None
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
                if (ed / f"{sha}.txt").read_bytes() != raw:
                    raise RuntimeError("persisted blob does not match its input")
            else:
                body1 = build_body(n + K, seed)
                st = R.RescueState(sd, thr)
                if cell == "epoch_first":
                    ns, (b, k) = tm(lambda: st.maybe_rescue(body1, WINDOW_PCT_ABOVE))
                    out.update(ns=ns, k=k, ok=(k == n))
                elif cell == "epoch_second":
                    b, k = st.maybe_rescue(body1, WINDOW_PCT_ABOVE)
                    require(k == n, f"setup call elided {k} blocks, expected {n}")
                    body2 = build_body(2 * n + K, seed)
                    ns, (b, k) = tm(lambda: st.maybe_rescue(body2, WINDOW_PCT_ABOVE))
                    out.update(ns=ns, k=k, ok=(k == 2 * n))
                elif cell in ("steady_below", "steady_above"):
                    b, k = st.maybe_rescue(body1, WINDOW_PCT_ABOVE)
                    require(k == n, f"setup call elided {k} blocks, expected {n}")
                    wp = WINDOW_PCT_BELOW if cell == "steady_below" else WINDOW_PCT_ABOVE
                    ns, (b, k) = tm(lambda: st.maybe_rescue(body1, wp))
                    out.update(ns=ns, k=k, ok=(k == n))
                    # second steady call in the same state (page cache and dentries hot)
                    ns2, (b, k2) = tm(lambda: st.maybe_rescue(body1, wp))
                    out.update(ns2=ns2, ok=out["ok"] and k2 == n)
                elif cell == "steady_settled":
                    b, k = st.maybe_rescue(body1, WINDOW_PCT_ABOVE)
                    require(k == n, f"setup call elided {k} blocks, expected {n}")
                    time.sleep(SETTLE_S)
                    b, k = st.maybe_rescue(body1, WINDOW_PCT_BELOW)
                    require(k == n, f"settling call elided {k} blocks, expected {n}")
                    ns, (b, k) = tm(lambda: st.maybe_rescue(body1, WINDOW_PCT_BELOW))
                    out.update(ns=ns, k=k, ok=(k == n))
                elif cell in ("save_repeat", "save_first"):
                    b, k = st.maybe_rescue(body1, WINDOW_PCT_ABOVE)
                    require(k == n, f"setup call elided {k} blocks, expected {n}")
                    if cell == "save_first":
                        for p in (st._path, getattr(st, "_last_good_path", None)):
                            if p is not None and Path(p).exists():
                                Path(p).unlink()
                    ino0 = st._path.stat().st_ino if st._path.exists() else None
                    ns, _ = tm(st._save)
                    # read back: v1.2.2's _save swallows errors, so only the file proves the save happened
                    try:
                        doc = json.loads(st._path.read_text(encoding="utf-8"))
                        # Trees up to 1.3.2 freeze positions ("elide", _elide); later
                        # trees freeze block ids ("elide_ids", _elide_ids).
                        frozen = _frozen(st)
                        saved = doc.get("elide_ids", doc.get("elide", []))
                        saved_ok = sorted(saved) == sorted(frozen) and len(frozen) == n
                        # both trees replace rescue.json via a new file, so a real save changes the inode
                        saved_ok = saved_ok and st._path.stat().st_ino != ino0
                    except (OSError, ValueError):
                        saved_ok = False
                    out.update(ns=ns, ok=saved_ok, size=st._path.stat().st_size if st._path.exists() else 0,
                               files=sorted(os.listdir(sd)))
                elif cell == "construct_existing":
                    b, k = st.maybe_rescue(body1, WINDOW_PCT_ABOVE)
                    require(k == n, f"setup call elided {k} blocks, expected {n}")
                    close(st)
                    st = None
                    gc.collect()
                    ns, st2 = tm(lambda: R.RescueState(sd, thr))
                    st = st2   # released in the finally below
                    out.update(ns=ns, ok=len(_frozen(st2)) == n)
                else:
                    raise RuntimeError("unknown cell " + cell)
        finally:
            if st is not None:
                close(st)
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


def arm_floor(xs) -> float:
    """Spread of one arm's own samples (time order): the larger of the first-half/second-half
    median difference (drift) and the even-index/odd-index median difference (parity)."""
    k = len(xs) // 2
    halves = abs(med(xs[:k]) - med(xs[len(xs) - k:]))
    parity = abs(med(xs[0::2]) - med(xs[1::2]))
    return max(halves, parity)


def timing_row(name: str, base_ns: list, head_ns: list, correct: bool, label: str = "interleaved") -> dict:
    """One rule for every row (see module docstring); samples are in time order and paired by round."""
    mb, mh = med(base_ns), med(head_ns)
    floor = max(arm_floor(base_ns), arm_floor(head_ns))
    delta = mh - mb
    if abs(delta) > 2 * floor:
        verdict = "slower" if delta > 0 else "faster"
    else:
        verdict = "within noise"
    diffs = [h - b for b, h in zip(base_ns, head_ns)]
    ms = 1e6
    return {
        "name": name, "unit": "ms per call",
        "base_median": round(mb / ms, 3), "base_p90": round(pct(base_ns, 90) / ms, 3),
        "head_median": round(mh / ms, 3), "head_p90": round(pct(head_ns, 90) / ms, 3),
        "delta_ms": round(delta / ms, 3),
        "delta_pct": round(100.0 * delta / mb, 2) if mb else None,
        "paired_median_delta": round(med(diffs) / ms, 3),
        "frac_pairs_head_slower": round(sum(1 for d in diffs if d > 0) / len(diffs), 3),
        "noise_floor": round(floor / ms, 3),
        "verdict": verdict,
        "samples": f"{len(base_ns)} per arm, {label}",
        "correct": correct,
    }


def print_table(rows: list) -> None:
    def pc(v):
        return "n/a" if v is None else f"{v:+.1f}"
    hdr = ("row", "base med", "base p90", "head med", "head p90", "delta ms", "delta %", "paired", "head slower",
           "floor", "verdict", "n")
    body = [(r["name"].split(" (")[0] + (" (2nd)" if "second consecutive" in r["name"] else ""),
             f"{r['base_median']:.3f}", f"{r['base_p90']:.3f}", f"{r['head_median']:.3f}",
             f"{r['head_p90']:.3f}", f"{r['delta_ms']:+.3f}", pc(r["delta_pct"]),
             f"{r['paired_median_delta']:+.3f}", f"{r['frac_pairs_head_slower']:.2f}",
             f"{r['noise_floor']:.3f}", r["verdict"], r["samples"].split(" ")[0]) for r in rows]
    w = [max(len(h), *(len(b[i]) for b in body)) for i, h in enumerate(hdr)]
    for ln in [hdr, *body]:
        print("  ".join(c.ljust(w[i]) if i in (0, 10) else c.rjust(w[i]) for i, c in enumerate(ln)))


# --------------------------------------------------------------------------- arms


def loadavg() -> list:
    try:
        return [round(x, 2) for x in os.getloadavg()]
    except OSError:
        return [0.0, 0.0, 0.0]


def wait_for_quiet(log: list) -> bool:
    """Wait (bounded) for the 1-minute load to fall to LOAD_LIMIT; True if it did."""
    la = loadavg()
    log.append({"t": round(time.time(), 1), "loadavg": la, "waited": False})
    waited = 0
    while la[0] > LOAD_LIMIT and waited < LOAD_WAIT_MAX_S:
        time.sleep(LOAD_STEP_S)
        waited += LOAD_STEP_S
        la = loadavg()
        log.append({"t": round(time.time(), 1), "loadavg": la, "waited": True})
    return la[0] <= LOAD_LIMIT


def arm_env(src: str, state: str, home: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(ENV_DROP_PREFIXES)}
    path = env.get("PATH", os.defpath)
    exe_dir = os.path.dirname(sys.executable)
    if exe_dir:
        path = exe_dir + os.pathsep + path
    env.update({
        "PATH": path, "PYTHONPATH": src, "PYTHONDONTWRITEBYTECODE": "1",
        "CTX_SEARCH_ENGINE": "python", "CTX_MAP_ENGINE": "builtin", "CTX_CODE_ENGINE": "ast",
        "CTX_STATE_HOME": state, "HOME": home,
        "XDG_CONFIG_HOME": os.path.join(home, ".config"), "XDG_CACHE_HOME": os.path.join(home, ".cache"),
        "XDG_DATA_HOME": os.path.join(home, ".local", "share"), "XDG_STATE_HOME": os.path.join(home, ".local", "state"),
    })
    return env


def kill_group(p: subprocess.Popen) -> None:
    """SIGKILL the child's whole process group (it was started with start_new_session=True)."""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


class Arm:
    def __init__(self, name, src, root, state, home):
        self.name, self.src = name, src
        self.p = subprocess.Popen(
            [sys.executable, "-P", os.path.abspath(__file__), "--worker", "--arm", name, "--src", src,
             "--root", root],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=arm_env(src, state, home), cwd=root,
            start_new_session=True)   # worker stderr is inherited from this process
        try:
            raw = self._readline("start the worker and import ctx")
            try:
                self.ready = json.loads(raw)
            except ValueError:
                raise RuntimeError(f"worker {name} wrote a non-JSON first line (its stderr is shown above): {raw!r}")
            if not Path(os.path.realpath(self.ready["ctx_file"])).is_relative_to(os.path.realpath(src)):
                raise RuntimeError(f"worker {name} imported ctx from {self.ready['ctx_file']}, not under {src}")
        except BaseException:
            kill_group(self.p)   # the caller never gets this Arm, so its finally cannot close it
            raise

    def _readline(self, step: str) -> str:
        r, _, _ = select.select([self.p.stdout], [], [], CALL_TIMEOUT_S)
        if not r:
            kill_group(self.p)
            raise SystemExit(f"timeout: worker {self.name} gave no answer within {CALL_TIMEOUT_S}s during: {step}")
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError(f"worker {self.name} exited (code {self.p.poll()}) during: {step}")
        return line

    def run(self, cmd: dict) -> dict:
        step = f"{cmd['cell']} n={cmd['n']} seed={cmd['seed']}"
        try:
            self.p.stdin.write(json.dumps(cmd) + "\n")
            self.p.stdin.flush()
        except OSError as exc:
            raise RuntimeError(f"worker {self.name} is gone ({exc}) before: {step}")
        raw = self._readline(step)
        try:
            r = json.loads(raw)
        except ValueError:
            raise RuntimeError(f"worker {self.name} wrote a non-JSON line during {step}: {raw[:400]!r}")
        if "error" in r:
            raise RuntimeError(f"worker {self.name} failed on {cmd}:\n{r['error']}")
        return r

    def close(self):
        try:
            self.p.stdin.write(json.dumps({"op": "quit"}) + "\n")
            self.p.stdin.flush()
            self.p.wait(timeout=20)
        except Exception:
            pass
        finally:
            kill_group(self.p)   # also reaps anything the worker left behind


def tool_path(name: str) -> str | None:
    p = shutil.which(name)
    return os.path.realpath(p) if p else None


def environment(git: str | None, stat: str | None, probe_dir: str, load_before, load_after) -> dict:
    def out(cmd, step):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip()
        except subprocess.TimeoutExpired:
            raise SystemExit(f"timeout: step '{step}' did not finish within 30s")
        except OSError:
            return ""
    return {
        "python": sys.version.split()[0], "git": out([git, "--version"], "git --version") if git else None,
        "cpu_count": os.cpu_count(), "platform": platform.platform(),
        "temp_dir_fs_type": out([stat, "-f", "-c", "%T", probe_dir], "stat -f") if stat else None,
        "loadavg_before": load_before, "loadavg_after": load_after,
    }


def rel_to_src(path: str, src: str, what: str) -> str:
    rp = Path(os.path.realpath(path))
    if not rp.is_relative_to(src):
        raise RuntimeError(f"{what} {path} is not under {src}")
    return rp.relative_to(src).as_posix()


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
    a = ap.parse_args()
    if a.worker:
        worker_main(a)
        return 0
    if not (a.base_src and a.head_src and a.out_dir):
        ap.error("--base-src, --head-src and --out-dir are required")
    if a.samples < 4 or a.warmups < 0:
        ap.error("--samples must be >= 4 and --warmups >= 0")
    if sys.version_info < (3, 11):
        raise SystemExit("Python 3.11+ is required (the arms reuse sys.executable)")

    git = tool_path("git")
    stat = tool_path("stat")
    srcs = {"base": os.path.realpath(a.base_src), "head": os.path.realpath(a.head_src)}
    if srcs["base"] == srcs["head"]:
        raise SystemExit(f"--base-src and --head-src resolve to the same directory: {srcs['base']}")
    for k, s in srcs.items():
        if not os.path.isfile(os.path.join(s, "ctx", "__init__.py")):
            ap.error(f"--{k}-src {s} has no ctx/__init__.py")
    out_dir = os.path.join(os.path.realpath(a.out_dir), NAME)
    os.makedirs(out_dir, exist_ok=True)

    work = tempfile.mkdtemp(prefix="ctx-timing-rescue-")
    load_log: list = []
    arms: dict = {}
    res: dict = {}
    try:
        quiet = wait_for_quiet(load_log)
        if not quiet:
            print(f"WARNING: 1-minute load average is still above {LOAD_LIMIT} after {LOAD_WAIT_MAX_S}s; "
                  "timings are from a busy machine", file=sys.stderr, flush=True)
        load_before = loadavg()
        cfg = {}
        for name, src in srcs.items():
            root = os.path.join(work, name)
            home = os.path.join(work, f"home-{name}")
            state = os.path.join(work, f"statehome-{name}")
            for d in (root, home, state):
                os.makedirs(d)
            cfg[name] = (src, root, state, home)
        for n, (s, r, st, h) in cfg.items():
            arms[n] = Arm(n, s, r, st, h)
        ctx_files = {n: rel_to_src(arms[n].ready["ctx_file"], srcs[n], "ctx.__file__") for n in arms}
        for n in arms:
            rel_to_src(arms[n].ready["rescue_file"], srcs[n], "ctx.rescue.__file__")
        versions = {n: arms[n].ready["version"] for n in arms}
        if versions["base"] == versions["head"]:
            print(f"WARNING: both trees report ctx.__version__ {versions['base']!r}; make sure --base-src and "
                  "--head-src are the two trees you mean to compare", file=sys.stderr, flush=True)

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
        keep_recent = {n: arms[n].ready["keep_recent"] for n in arms}
        layouts = {n: arms[n].ready["state_dir_layout"] for n in arms}
        env_info = environment(git, stat, work, load_before, load_after)
        env_info["load_log"] = load_log
        env_info["quiet_machine"] = quiet
    finally:
        for ar in arms.values():
            ar.close()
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
        "ctx_versions": versions,
        "environment": env_info,
        "inputs": {
            "seeds": f"{SEED_BASE} + sample index, same for both arms",
            "cells": [{"cell": c, "n": n} for c, n in CELLS],
            "samples_per_cell_per_arm": a.samples, "warmups_per_cell_per_arm": a.warmups,
            "block_bytes": BLOCK, "keep_recent": keep_recent,
            "window_pct": {"threshold": WINDOW_PCT_THRESHOLD, "above": WINDOW_PCT_ABOVE, "below": WINDOW_PCT_BELOW},
            "state_dir_layout": layouts,
            "all_cells_correct": all(d["correct"] for d in res.values()),
        },
    }
    Path(out_dir, "summary.json").write_text(json.dumps(summary, indent=1))
    print()
    print_table(rows)
    print(f"\nctx files (relative to each src): {json.dumps(ctx_files)}  versions: {json.dumps(versions)}")
    print(f"summary: {os.path.join(out_dir, 'summary.json')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
