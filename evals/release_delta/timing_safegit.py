#!/usr/bin/env python3
"""Release-delta eval (wall clock): cost of routing sidecar git calls through ctx.safegit.

What it measures
    Per-call wall time of the git-backed ctx operations in two source trees (for
    example v1.2.2, where each call site runs a plain `subprocess.run(["git", ...])`,
    against v1.3.0, where every call goes through ctx.safegit: absolute git path,
    scrubbed environment, `-c` hardening prelude, --no-ext-diff/--no-textconv for
    diffing subcommands). Seven A/B rows, each the same real ctx function in both
    trees: workspace._git_toplevel (rev-parse), Workspace.git_dirty (status),
    Workspace.list_files (ls-files -z plus its Python post-processing),
    searchq.history type:commit (log --grep), searchq.history type:diff (log -G),
    searchq.last_change(rel) (log -1) and searchq.last_change(rel, line=3)
    (blame, then show: two spawns). Three more rows are a HEAD-only isolation of
    the wrapper itself: `safegit.run` against a bare absolute-path
    `subprocess.run([git, ...])` for rev-parse HEAD, status --porcelain and the
    history log argv. summary["isolation_variants"] adds the other variants (git
    resolved by name via PATH, scrubbed env only, prelude only, ...) and
    summary["python_only_us"] the pure-Python cost of git_exe(), env() and argv().
    summary["diagnostics"] adds a three-way run that answers whether the A/B gap
    comes from BASE looking `git` up on PATH: the BASE worker is also timed with
    subprocess.run patched (outside the timed window) to rewrite argv[0] "git"
    to the absolute path, interleaved with plain BASE and with HEAD.
    The clock is time.perf_counter_ns inside one long-lived worker process per
    arm around the single call, so interpreter start and the pipe round trip are
    excluded. The return value's digest is compared between arms for every op.

Real code driven per tree
    ctx.workspace.resolve_workspace / _git_toplevel / Workspace.git_dirty /
    Workspace.list_files, ctx.searchq.parse / history / last_change, and (HEAD
    only) ctx.safegit.run / env / argv / git_exe, in a worker process with
    the arm environment described below. Each arm gets a copy of one
    deterministic repo built at run time (random.Random(20240611); 200 commits,
    300 tracked files in 20 dirs, fixed identities and dates, then left dirty
    with 5 modified tracked and 5 untracked files; index refreshed after a 2.1 s
    pause). The worker checks that ctx.__file__ lies under its --src; the parent
    re-checks and records it (relative to the arm's src, e.g. ctx/__init__.py).
    The parent process is stdlib-only and never imports ctx.

Arm environment
    Start from os.environ, drop every key starting with CTX_, PYTHON, XDG_ or
    GIT_, then set: PATH (dirname(sys.executable) prepended when non-empty),
    PYTHONPATH=<that tree's src>, PYTHONDONTWRITEBYTECODE=1,
    CTX_SEARCH_ENGINE=python, CTX_MAP_ENGINE=builtin, CTX_CODE_ENGINE=ast, a
    fresh temp CTX_STATE_HOME and HOME per arm, XDG_CONFIG_HOME / XDG_DATA_HOME /
    XDG_CACHE_HOME / XDG_STATE_HOME under that temp dir. Deliberate additions:
    GIT_CONFIG_GLOBAL=/dev/null and LANG=LC_ALL=C (so git output and config do
    not depend on the operator's machine).

How to run (from the repo root)
    git fetch --tags origin
    git worktree add ../sj-v1.2.2 v1.2.2
    git worktree add ../sj-v1.3.0 v1.3.0
    python evals/release_delta/timing_safegit.py \\
        --base-src ../sj-v1.2.2/src --head-src ../sj-v1.3.0/src \\
        --out-dir <dir> [--samples N] [--iso-samples N] [--warmups N]
    Launch it with a Python 3.11+ that has ctx's dependencies installed: the
    worker processes reuse sys.executable. It needs a POSIX system (select on
    pipes, process groups, os.getloadavg); it does not read /proc. Writes
    <out-dir>/timing_safegit/{base,head}.json (raw per-sample ns, including every
    diagnostic variant: base.json holds the "base" and "base_abs_git" variants,
    head.json the "head" variant), <out-dir>/timing_safegit/summary.json, and
    prints the rows. The scratch repo lives in a work-* directory under
    <out-dir>/timing_safegit and is removed at the end. Defaults: 120 samples per
    op per arm (A/B and diagnostics), 150 per isolation variant, 15 discarded
    warm-ups. Op order is shuffled per round (fixed seed) and the arm that goes
    first alternates every round. Run it alone on a quiet machine: it waits (at
    most 3 minutes, 10 s steps) for the 1-minute load average to fall to 1.5
    first and records in summary load_log whether it gave up waiting. Every
    subprocess has a timeout and workers run in their own process group, which
    is killed on failure. A digest mismatch between arms fails the run, but
    summary.json and the raw files are still written (valid=false). A safegit
    Refusal, a failed git call or a timeout stops the run with an error naming
    the op and arm, and writes no summary.

    Verdict rule (one rule for every row): noise_floor = max over the two arms of
    BOTH |median(first half) - median(second half)| AND |median(even-index
    samples) - median(odd-index samples)|; 'slower' or 'faster' only if
    |median(head) - median(base)| > 2 * noise_floor, else 'within noise'. Every
    row is paired by round, so it also reports paired_median_delta (median of
    head - base per round) and frac_pairs_head_slower. For the isolation rows
    "base" is the bare absolute-path git call and "head" is safegit.run, both in
    the HEAD worker. Earlier versions of this runner used the half-split
    floor alone, so verdicts computed with that rule are not directly comparable.

Limits
    The A/B rows compare whole trees, not just safegit: BASE and HEAD also differ
    in call-site env handling and surrounding workspace/searchq code, so only the
    isolation and diagnostics rows say where a difference comes from. 'within
    noise' means "not resolvable here" with these samples and the noise floor,
    and rows near the 2x line can flip between runs. The repo and state dirs are
    built once per run, not per sample (all operations are read-only).
"""
from __future__ import annotations

import argparse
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

NAME = "timing_safegit"
SEED = 20240611
N_COMMITS = 200
N_FILES = 300
N_DIRS = 20
WARMUP = 15
SAMPLES = 120          # per op per arm (interleaved)
SAMPLES_ISO = 150      # per variant in the HEAD wrapper isolation
LOAD_LIMIT = 1.5
LOAD_WAIT_MAX_S = 180
LOAD_STEP_S = 10
CALL_TIMEOUT_S = 60
REL_FILE = "d03/f0103.py"

# op key -> row name (the names used by the earlier release report)
AB_NAMES = {
    "toplevel(rev-parse --show-toplevel)": "workspace._git_toplevel (rev-parse --show-toplevel)",
    "git_dirty(status --porcelain)": "Workspace.git_dirty (status --porcelain)",
    "list_files(ls-files -z)": "Workspace.list_files (ls-files -z, 300 tracked + 5 untracked, includes Python post-processing)",
    "history type:commit (log --grep)": "searchq.history type:commit (log --grep --name-only, max 50)",
    "history type:diff (log -G)": "searchq.history type:diff (log -G needle_17)",
    "last_change(log -1 -- file)": "searchq.last_change(rel) (log -1 -- file)",
    "last_change line=3 (blame+show)": "searchq.last_change(rel, line=3) (git blame + git show: 2 spawns)",
}
ISO_REF = {
    "rev-parse HEAD": ("rev-parse HEAD | bare abs git, inherited env", "rev-parse HEAD | safegit.run",
                       "ISOLATION (HEAD worker): rev-parse HEAD, safegit.run vs bare absolute-path git"),
    "status --porcelain": ("status --porcelain | bare abs git, inherited env", "status --porcelain | safegit.run",
                           "ISOLATION (HEAD worker): status --porcelain, safegit.run vs bare absolute-path git"),
    "log --grep": ("log --grep | bare abs git, inherited env (BASE-style)", "log --grep | safegit.run",
                   "ISOLATION (HEAD worker): log --grep (history argv), safegit.run vs bare absolute-path git"),
}
PY_ONLY = ("py-only safegit.git_exe()", "py-only safegit.env()", "py-only safegit.argv('rev-parse','HEAD')")


# --------------------------------------------------------------------------- worker


def under(path, root) -> bool:
    return Path(os.path.realpath(path)).is_relative_to(Path(os.path.realpath(root)))


def worker_main(a) -> None:
    # Protocol channel: a private dup of the pipe on fd 1; fd 1 and sys.stdout then point at
    # stderr so anything ctx (or a child) prints cannot corrupt the JSON lines.
    proto = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    import ctx
    src = os.path.realpath(a.src)
    if not under(ctx.__file__, src):
        raise RuntimeError(f"ctx imported from {ctx.__file__}, not under --src {src}")
    from ctx import workspace, searchq
    GIT = a.git
    repo = a.repo
    ws = workspace.resolve_workspace(repo)
    sg = None
    if a.arm == "head":
        from ctx import safegit as sg
    q_commit = searchq.parse(["type:commit", "fix"])
    q_diff = searchq.parse(["type:diff", "needle_17"])

    def dg(x) -> str:
        if isinstance(x, str):
            x = x.encode()
        if not isinstance(x, bytes):
            x = repr(x).encode()
        return hashlib.sha256(x).hexdigest()[:12]

    def op_toplevel():
        return str(workspace._git_toplevel(Path(repo))).replace(repo, "<REPO>")

    def op_dirty():
        return ws.git_dirty()

    def op_list_files():
        return ws.list_files()

    def op_history_commit():
        return [r.payload() for r in searchq.history(ws, q_commit)]

    def op_history_diff():
        return [r.payload() for r in searchq.history(ws, q_diff)]

    def op_last_change_log():
        r = searchq.last_change(ws, REL_FILE)
        return r.payload() if r else None

    def op_last_change_blame():
        r = searchq.last_change(ws, REL_FILE, line=3)   # blame + show: two git spawns
        return r.payload() if r else None

    ops = {
        "toplevel(rev-parse --show-toplevel)": op_toplevel,
        "git_dirty(status --porcelain)": op_dirty,
        "list_files(ls-files -z)": op_list_files,
        "history type:commit (log --grep)": op_history_commit,
        "history type:diff (log -G)": op_history_diff,
        "last_change(log -1 -- file)": op_last_change_log,
        "last_change line=3 (blame+show)": op_last_change_blame,
    }
    if sg is not None:
        import subprocess as sp
        e_scrub = sg.env()
        pre = sg.argv("rev-parse", "HEAD", exe=GIT)
        pre_st = sg.argv("status", "--porcelain", exe=GIT)

        def bare(argv, env=None):
            return sp.run(argv, cwd=repo, env=env, capture_output=True, timeout=30)

        logargs = ["log", f"--max-count={int(searchq.HISTORY_MAX)}", "--date=short",
                   "--format=%x1e%h%x1f%ad%x1f%an%x1f%s", "--name-only", "--no-merges",
                   "--grep", "fix", "--extended-regexp"]

        def with_flags(args, flags):
            a2 = list(args)
            a2[1:1] = flags
            return a2

        iso = {
            "rev-parse HEAD | safegit.run": lambda: sg.run(repo, "rev-parse", "HEAD"),
            "rev-parse HEAD | bare abs git, inherited env": lambda: bare([GIT, "rev-parse", "HEAD"]),
            "rev-parse HEAD | bare 'git' by name, inherited env": lambda: bare(["git", "rev-parse", "HEAD"]),
            "rev-parse HEAD | bare + scrubbed env only": lambda: bare([GIT, "rev-parse", "HEAD"], e_scrub),
            "rev-parse HEAD | bare + prelude -c flags only": lambda: bare(pre),
            "rev-parse HEAD | bare + prelude + scrubbed env": lambda: bare(pre, e_scrub),
            "status --porcelain | safegit.run": lambda: sg.run(repo, "status", "--porcelain"),
            "status --porcelain | bare abs git, inherited env": lambda: bare([GIT, "status", "--porcelain"]),
            "status --porcelain | bare + scrubbed env only": lambda: bare([GIT, "status", "--porcelain"], e_scrub),
            "status --porcelain | bare + prelude only": lambda: bare(pre_st),
            "status --porcelain | bare + --no-optional-locks only": lambda: bare([GIT, "--no-optional-locks", "status", "--porcelain"]),
            "status --porcelain | bare + prelude + scrubbed env": lambda: bare(pre_st, e_scrub),
            "log --grep | safegit.run": lambda: sg.run(repo, *logargs, text=True),
            "log --grep | bare abs git, inherited env (BASE-style)": lambda: bare([GIT, *logargs]),
            "log --grep | bare + scrubbed env only": lambda: bare([GIT, *logargs], e_scrub),
            "log --grep | bare + prelude -c flags only (no diff flags)": lambda: bare([GIT, *sg.PRELUDE, *logargs]),
            "log --grep | bare + --no-ext-diff --no-textconv only": lambda: bare([GIT, *with_flags(logargs, ["--no-ext-diff", "--no-textconv"])]),
            "log --grep | bare + prelude + diff flags + scrubbed env (= safegit)": lambda: bare(sg.argv(*logargs, exe=GIT), e_scrub),
            "py-only safegit.git_exe()": lambda: sg.git_exe(),
            "py-only safegit.env()": lambda: sg.env(),
            "py-only safegit.argv('rev-parse','HEAD')": lambda: sg.argv("rev-parse", "HEAD"),
        }
        ops.update(iso)

    # Diagnostic: BASE call sites run subprocess.run(["git", ...]). Swapping
    # subprocess.run (outside the timed window) to rewrite argv[0] "git" to the
    # absolute path shows what the PATH lookup costs, with BASE code otherwise
    # unchanged.
    real_run = subprocess.run

    def abs_run(argv, *args, **kw):
        if isinstance(argv, (list, tuple)) and argv and argv[0] == "git":
            argv = [GIT, *argv[1:]]
        return real_run(argv, *args, **kw)

    def respond(obj):
        proto.write(json.dumps(obj) + "\n")
        proto.flush()

    import shutil as _sh
    respond({"ready": True, "ctx_file": ctx.__file__, "ops": list(ops), "pid": os.getpid(),
             "version": getattr(ctx, "__version__", None), "git_by_name": _sh.which("git")})
    for line in sys.stdin:
        cmd = json.loads(line)
        if cmd["cmd"] == "quit":
            break
        fn = ops[cmd["op"]]
        patched = bool(cmd.get("abs_git"))
        if patched:
            subprocess.run = abs_run
        try:
            t0 = time.perf_counter_ns()
            res = fn()
            t1 = time.perf_counter_ns()
        except Exception as exc:   # report, do not time: the parent turns this into a failed run
            respond({"ns": 0, "digest": "", "ok": False, "error": f"{type(exc).__name__}: {exc}"})
            continue
        finally:
            subprocess.run = real_run
        if isinstance(res, subprocess.CompletedProcess):
            ok = res.returncode == 0
            d = dg(res.stdout)
            err = None if ok else f"returncode {res.returncode}"
        elif sg is not None and isinstance(res, sg.Refusal):
            ok, d, err = False, "", f"safegit Refusal: {res.reason}"
        else:
            ok, d, err = True, dg(res), None
        respond({"ns": t1 - t0, "digest": d, "ok": ok, "error": err})


# --------------------------------------------------------------------------- repo


def kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def run_group(step: str, argv: list, *, cwd=None, env=None, timeout: float = 60, check: bool = True):
    """subprocess.run with a timeout, in its own session; the whole process group is killed on
    timeout. A timeout (or, with check, a non-zero exit) becomes a SystemExit naming the step."""
    p = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(p.pid)
        p.communicate()
        raise SystemExit(f"step '{step}' timed out after {timeout}s")
    finally:
        kill_group(p.pid)   # stray grandchildren, if any
    if check and p.returncode != 0:
        raise SystemExit(f"step '{step}' failed (exit {p.returncode}): {err.decode('utf-8', 'replace')[:300]}")
    return p.returncode, out, err


def git_env(path: str, git_dir: str) -> dict:
    return {
        "PATH": git_dir + os.pathsep + os.defpath, "HOME": os.path.join(path, ".homeless"),
        "LANG": "C", "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "Probe Author", "GIT_AUTHOR_EMAIL": "probe@example.invalid",
        "GIT_COMMITTER_NAME": "Probe Author", "GIT_COMMITTER_EMAIL": "probe@example.invalid",
    }


def build_repo(git: str, path: str) -> dict:
    rng = random.Random(SEED)
    os.makedirs(path)
    env = git_env(path, os.path.dirname(git))

    def g(*args, date=None):
        e = dict(env)
        if date:
            e["GIT_AUTHOR_DATE"] = e["GIT_COMMITTER_DATE"] = date
        return run_group(f"build repo: git {args[0]}", [git, *args], cwd=path, env=e)[1]

    g("init", "-q", "-b", "main")
    files = [f"d{i % N_DIRS:02d}/f{i:04d}.py" for i in range(N_FILES)]
    for d in range(N_DIRS):
        os.makedirs(f"{path}/d{d:02d}", exist_ok=True)

    def body(i, v):
        lines = [f"# file {i} version {v}"] + [
            f"def fn_{i}_{k}(x):\n    return x + {rng.randrange(1000)}  # needle_{rng.randrange(40)}"
            for k in range(25)]
        return "\n".join(lines) + "\n"

    for i, f in enumerate(files):
        with open(f"{path}/{f}", "w") as fh:
            fh.write(body(i, 0))
    g("add", "-A")
    g("commit", "-q", "-m", "initial import", date="1700000000 +0000")
    verbs = ["fix", "add", "refactor", "tune", "drop", "extend"]
    for c in range(1, N_COMMITS):
        for i in rng.sample(range(N_FILES), rng.choice([1, 2, 3])):
            with open(f"{path}/{files[i]}", "w") as fh:
                fh.write(body(i, c))
        g("add", "-A")
        g("commit", "-q", "-m", f"{rng.choice(verbs)} thing {c} in module {rng.randrange(50)}",
          date=f"{1700000000 + c * 3600} +0000")
    # a dev-like dirty state: 5 modified tracked files, 5 untracked
    for i in (3, 50, 111, 200, 299):
        with open(f"{path}/{files[i]}", "a") as fh:
            fh.write("# local edit\n")
    for k in range(5):
        with open(f"{path}/d00/untracked_{k}.txt", "w") as fh:
            fh.write("scratch\n")
    head = g("rev-parse", "HEAD").decode().strip()
    nfiles = len(g("ls-files").decode().split())
    ncommits = int(g("rev-list", "--count", "HEAD").decode())
    return {"head": head, "tracked_files": nfiles, "commits": ncommits}


def refresh_index(git: str, path: str) -> None:
    time.sleep(2.1)  # clear git's racy-timestamp window, then refresh the index with plain git
    env = git_env(path, os.path.dirname(git))
    run_group("refresh index: git status", [git, "status", "--porcelain"], cwd=path, env=env)
    run_group("refresh index: git update-index", [git, "update-index", "--refresh", "--really-refresh"],
              cwd=path, env=env, check=False)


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


def parity_floor(xs) -> float:
    return abs(med(xs[0::2]) - med(xs[1::2]))


def sample_floor(xs) -> float:
    """Noise of one arm's time-ordered samples: first/second half and even/odd splits, worst of both."""
    return max(half_floor(xs), parity_floor(xs))


def timing_row(name: str, base_ns: list, head_ns: list, label: str = "interleaved") -> dict:
    """One rule for every row (see module docstring); samples are in time order and paired by round."""
    if len(base_ns) != len(head_ns):
        raise RuntimeError(f"row {name!r}: unpaired sample counts {len(base_ns)} vs {len(head_ns)}")
    mb, mh = med(base_ns), med(head_ns)
    floor = max(sample_floor(base_ns), sample_floor(head_ns))
    delta = mh - mb
    diffs = [h - b for b, h in zip(base_ns, head_ns)]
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
        "paired_median_delta": round(med(diffs) / ms, 3),
        "frac_pairs_head_slower": round(sum(1 for d in diffs if d > 0) / len(diffs), 3),
        "verdict": verdict,
        "samples": f"{len(base_ns)} per arm, {label}",
    }


def print_table(rows: list) -> None:
    hdr = ("row", "base med", "base p90", "head med", "head p90", "delta ms", "delta %", "floor",
           "pair delta", "head slower", "verdict", "n")
    body = [(r["name"], f"{r['base_median']:.3f}", f"{r['base_p90']:.3f}", f"{r['head_median']:.3f}",
             f"{r['head_p90']:.3f}", f"{r['delta_ms']:+.3f}", f"{r['delta_pct']:+.1f}", f"{r['noise_floor']:.3f}",
             f"{r['paired_median_delta']:+.3f}", f"{r['frac_pairs_head_slower']:.2f}",
             r["verdict"], r["samples"].split(" ")[0]) for r in rows]
    w = [max(len(h), *(len(b[i]) for b in body)) for i, h in enumerate(hdr)]
    for ln in [hdr, *body]:
        print("  ".join(c.ljust(w[i]) if i in (0, 10) else c.rjust(w[i]) for i, c in enumerate(ln)))


# --------------------------------------------------------------------------- arms


def loadavg() -> list | None:
    try:
        return [round(x, 2) for x in os.getloadavg()]
    except OSError:
        return None


def wait_for_quiet(log: list) -> bool:
    """Wait (bounded) for the 1-minute load average to fall to LOAD_LIMIT. Returns True if it did
    (or the load is unknown, which is logged as such); False if the wait gave up while still loaded."""
    la = loadavg()
    log.append({"t": round(time.time(), 1), "loadavg": la, "waited": False})
    waited = 0
    while la is not None and la[0] > LOAD_LIMIT and waited < LOAD_WAIT_MAX_S:
        time.sleep(LOAD_STEP_S)
        waited += LOAD_STEP_S
        la = loadavg()
        log.append({"t": round(time.time(), 1), "loadavg": la, "waited": True})
    if la is None:
        log.append({"unknown_load": True})
        print("WARNING: load average unavailable; cannot tell whether the machine is quiet", file=sys.stderr)
        return True
    timed_out = la[0] > LOAD_LIMIT
    log.append({"timed_out": timed_out, "waited_s": waited, "final_load1": la[0]})
    if timed_out:
        print(f"WARNING: load average still {la[0]} (> {LOAD_LIMIT}) after waiting {waited}s; "
              "timings were taken on a busy machine", file=sys.stderr)
    return not timed_out


# Prefixes dropped from the inherited environment before the documented arm env is applied.
ENV_DROP_PREFIXES = ("CTX_", "PYTHON", "XDG_", "GIT_")


def arm_env(src: str, state: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(ENV_DROP_PREFIXES)}
    path = env.get("PATH", os.defpath)
    exe_dir = os.path.dirname(sys.executable)
    env["PATH"] = exe_dir + os.pathsep + path if exe_dir else path
    env.update({
        "PYTHONPATH": src, "PYTHONDONTWRITEBYTECODE": "1",
        "CTX_SEARCH_ENGINE": "python", "CTX_MAP_ENGINE": "builtin", "CTX_CODE_ENGINE": "ast",
        "CTX_STATE_HOME": state, "HOME": state,
        "XDG_CONFIG_HOME": os.path.join(state, "xdg", "config"),
        "XDG_DATA_HOME": os.path.join(state, "xdg", "data"),
        "XDG_CACHE_HOME": os.path.join(state, "xdg", "cache"),
        "XDG_STATE_HOME": os.path.join(state, "xdg", "state"),
        # deliberate additions (see module docstring)
        "GIT_CONFIG_GLOBAL": os.devnull, "LANG": "C", "LC_ALL": "C",
    })
    return env


class Arm:
    def __init__(self, name, src, repo, state, git, registry: list):
        self.name, self.src, self.repo = name, src, repo
        self.env = arm_env(src, state)
        self.p = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--worker", "--arm", name, "--src", src,
             "--repo", repo, "--git", git],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=self.env, cwd=state,
            start_new_session=True)
        registry.append(self)   # registered before anything can fail, so cleanup always sees it
        self.ready = json.loads(self._readline("startup"))
        if not under(self.ready["ctx_file"], src):
            raise RuntimeError(f"worker {name}: ctx imported from {self.ready['ctx_file']}, not under {src}")

    def _readline(self, what: str) -> str:
        r, _, _ = select.select([self.p.stdout], [], [], CALL_TIMEOUT_S)
        if not r:
            self.kill()
            raise SystemExit(f"step '{what}': worker {self.name} gave no answer within {CALL_TIMEOUT_S}s")
        line = self.p.stdout.readline()
        if not line:
            code = self.p.poll()
            self.kill()
            raise SystemExit(f"step '{what}': worker {self.name} exited (code {code})")
        return line

    def kill(self):
        kill_group(self.p.pid)
        try:
            self.p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass

    def call(self, op, abs_git=False):
        try:
            self.p.stdin.write(json.dumps({"cmd": "run", "op": op, "abs_git": abs_git}) + "\n")
            self.p.stdin.flush()
        except OSError as e:
            self.kill()
            raise SystemExit(f"step 'call {op}': worker {self.name} pipe failed: {e}")
        return json.loads(self._readline(f"call {op}"))

    def close(self):
        try:
            self.p.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
            self.p.stdin.flush()
            self.p.wait(timeout=10)
        except Exception:
            pass
        self.kill()   # whole process group, in every case


def tool_path(name: str) -> str | None:
    p = shutil.which(name)
    return os.path.realpath(p) if p else None


def environment(git: str, stat: str | None, probe_dir: str, load_before, load_after) -> dict:
    def out(step, cmd):
        try:
            return run_group(step, cmd, timeout=30, check=False)[1].decode("utf-8", "replace").strip()
        except (OSError, SystemExit):
            return ""
    return {
        "python": sys.version.split()[0], "git": out("git --version", [git, "--version"]),
        "cpu_count": os.cpu_count(), "platform": platform.platform(),
        "work_dir_fs_type": out("stat -f", [stat, "-f", "-c", "%T", probe_dir]) if stat else None,
        "loadavg_before": load_before, "loadavg_after": load_after,
    }


# --------------------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description="Wall-clock cost of ctx.safegit: base tree vs head tree.")
    ap.add_argument("--base-src", help="src dir of the base tree (contains ctx/)")
    ap.add_argument("--head-src", help="src dir of the head tree (contains ctx/)")
    ap.add_argument("--out-dir")
    ap.add_argument("--samples", type=int, default=SAMPLES, help=f"timed samples per op per arm (default {SAMPLES})")
    ap.add_argument("--iso-samples", type=int, default=SAMPLES_ISO,
                    help=f"timed samples per isolation variant (default {SAMPLES_ISO})")
    ap.add_argument("--warmups", type=int, default=WARMUP, help=f"discarded warm-ups per op per arm (default {WARMUP})")
    ap.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--arm", help=argparse.SUPPRESS)
    ap.add_argument("--src", help=argparse.SUPPRESS)
    ap.add_argument("--repo", help=argparse.SUPPRESS)
    ap.add_argument("--git", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.worker:
        worker_main(a)
        return 0
    if not (a.base_src and a.head_src and a.out_dir):
        ap.error("--base-src, --head-src and --out-dir are required")
    if a.samples < 4 or a.iso_samples < 4:
        ap.error("--samples and --iso-samples must be >= 4")

    git = tool_path("git")
    if not git:
        raise SystemExit("required tool not found on PATH: git")
    stat = tool_path("stat")
    srcs = {"base": os.path.realpath(a.base_src), "head": os.path.realpath(a.head_src)}
    if srcs["base"] == srcs["head"]:
        raise SystemExit(f"--base-src and --head-src resolve to the same directory: {srcs['base']}")
    for k, s in srcs.items():
        if not os.path.isfile(os.path.join(s, "ctx", "__init__.py")):
            ap.error(f"--{k}-src {s} has no ctx/__init__.py")
    out_dir = os.path.join(os.path.realpath(a.out_dir), NAME)
    os.makedirs(out_dir, exist_ok=True)

    work = tempfile.mkdtemp(prefix="work-", dir=out_dir)
    load_log: list = []
    workers: list = []
    arms: dict = {}
    try:
        fs_dir = work
        wait_for_quiet(load_log)
        load_before = loadavg()
        master = os.path.join(work, "master")
        info = build_repo(git, master)
        cfg = {}
        for name, src in srcs.items():
            rp = os.path.join(work, f"{name}-repo")
            shutil.copytree(master, rp, symlinks=True)
            refresh_index(git, rp)
            st = os.path.join(work, f"{name}-state")
            os.makedirs(st)
            cfg[name] = (src, rp, st)
        for n, (s_, r_, st_) in cfg.items():
            arms[n] = Arm(n, s_, r_, st_, git, workers)
        # ctx files recorded relative to the arm's src; the absolute check stays in memory
        ctx_files = {}
        for n in arms:
            cf = os.path.realpath(arms[n].ready["ctx_file"])
            if not under(cf, srcs[n]):
                raise RuntimeError(f"{n}: ctx imported from {cf}, not under {srcs[n]}")
            ctx_files[n] = os.path.relpath(cf, srcs[n])

        common_ops = list(arms["base"].ready["ops"])
        head_ops = arms["head"].ready["ops"]
        if common_ops != [o for o in head_ops if o in common_ops]:
            raise RuntimeError(f"op order differs between arms: {common_ops} vs {head_ops}")
        if set(common_ops) != set(AB_NAMES):
            raise RuntimeError(f"unexpected common op set: {common_ops}")
        iso_ops = [o for o in head_ops if o not in common_ops]
        order_rng = random.Random(SEED)

        # ---- A/B: same real function in both trees, interleaved
        samples = {(o, n): [] for o in common_ops for n in arms}
        digests: dict = {}
        for o in common_ops:   # warm-up, discarded
            for _ in range(a.warmups):
                for n in ("base", "head"):
                    r = arms[n].call(o)
                    if not r["ok"]:
                        raise SystemExit(f"A/B op {o!r} failed in warm-up in the {n} arm: {r.get('error')}")
        print(f"A/B: {a.samples} samples x {len(common_ops)} ops x 2 arms", flush=True)
        for i in range(a.samples):
            ops_i = common_ops[:]
            order_rng.shuffle(ops_i)               # op order varies per round
            for o in ops_i:
                pair = ["base", "head"] if i % 2 == 0 else ["head", "base"]   # alternate who goes first
                for n in pair:
                    r = arms[n].call(o)
                    if not r["ok"]:
                        raise SystemExit(f"A/B op {o!r} failed in the {n} arm: {r.get('error')}")
                    samples[(o, n)].append(r["ns"])
                    digests.setdefault((o, n), set()).add(r["digest"])

        # ---- HEAD-only wrapper isolation (interleaved variants in the one HEAD worker)
        iso = {o: [] for o in iso_ops}
        iso_digests: dict = {o: set() for o in iso_ops}
        for o in iso_ops:
            for _ in range(a.warmups):
                r = arms["head"].call(o)
                if not r["ok"]:
                    raise SystemExit(f"isolation variant {o!r} failed in warm-up: {r.get('error')}")
        print(f"isolation: {a.iso_samples} samples x {len(iso_ops)} variants (HEAD worker)", flush=True)
        for i in range(a.iso_samples):
            ops_i = iso_ops[:]
            order_rng.shuffle(ops_i)
            for o in ops_i:
                r = arms["head"].call(o)
                if not r["ok"]:
                    raise SystemExit(f"isolation variant {o!r} failed: {r.get('error')}")
                iso[o].append(r["ns"])
                iso_digests[o].add(r["digest"])

        # ---- diagnostic: BASE by-name git vs BASE absolute git vs HEAD, three-way interleave
        variants = ("base", "base_abs_git", "head")
        diag = {(o, v): [] for o in common_ops for v in variants}
        diag_digests: dict = {}
        for o in common_ops:
            for _ in range(a.warmups):
                for n, kw in (("base_abs_git", {"abs_git": True}), ("base", {}), ("head", {})):
                    r = arms["head" if n == "head" else "base"].call(o, **kw)
                    if not r["ok"]:
                        raise SystemExit(f"diagnostic op {o!r} failed in warm-up ({n}): {r.get('error')}")
        print(f"diagnostics: {a.samples} samples x {len(common_ops)} ops x 3 variants", flush=True)
        perms = [("base", "base_abs_git", "head"), ("head", "base_abs_git", "base"),
                 ("base_abs_git", "head", "base"), ("base", "head", "base_abs_git"),
                 ("head", "base", "base_abs_git"), ("base_abs_git", "base", "head")]
        for i in range(a.samples):
            ops_i = common_ops[:]
            order_rng.shuffle(ops_i)
            for o in ops_i:
                for v in perms[i % len(perms)]:
                    arm = arms["head" if v == "head" else "base"]
                    r = arm.call(o, abs_git=(v == "base_abs_git"))
                    if not r["ok"]:
                        raise SystemExit(f"diagnostic op {o!r} variant {v} failed: {r.get('error')}")
                    diag[(o, v)].append(r["ns"])
                    diag_digests.setdefault((o, v), set()).add(r["digest"])
        load_after = loadavg()
        gbn = {n: arms[n].ready["git_by_name"] for n in arms}
        git_by_name_is_same_binary = {n: (os.path.realpath(w) == git if w else None) for n, w in gbn.items()}
        versions = {n: arms[n].ready["version"] for n in arms}
        env_info = environment(git, stat, fs_dir, load_before, load_after)
    finally:
        for ar in workers:
            ar.close()
        shutil.rmtree(work, ignore_errors=True)

    # ------------------------------------------------------------------ rows
    rows = []
    for o in common_ops:
        rows.append(timing_row(AB_NAMES[o], samples[(o, "base")], samples[(o, "head")]))
    for key, (bare_op, sg_op, label) in ISO_REF.items():
        rows.append(timing_row(label, iso[bare_op], iso[sg_op]))

    iso_variants = {}
    for o in iso_ops:
        x = iso[o]
        e = {"n": len(x), "median_ms": round(med(x) / 1e6, 4), "p90_ms": round(pct(x, 90) / 1e6, 4),
             "min_ms": round(min(x) / 1e6, 4), "noise_floor_ms": round(sample_floor(x) / 1e6, 4)}
        if o in PY_ONLY:
            e["median_us"] = round(med(x) / 1e3, 2)
        else:
            ref = next(v[0] for k, v in ISO_REF.items() if o.startswith(k))
            if o != ref:
                e["delta_vs_bare_abs_ms"] = round((med(x) - med(iso[ref])) / 1e6, 4)
        iso_variants[o] = e
    python_only_us = {o: iso_variants[o]["median_us"] for o in PY_ONLY}

    diagnostics = {
        "note": "three-way interleave in the BASE and HEAD workers; base_abs_git = BASE code with argv[0] 'git' "
                "rewritten to the absolute git path by a swapped subprocess.run (outside the timed window)",
        "base_by_name_vs_base_abs_git": [
            timing_row(AB_NAMES[o], diag[(o, "base")], diag[(o, "base_abs_git")], "interleaved 3-way")
            for o in common_ops],
        "base_abs_git_vs_head": [
            timing_row(AB_NAMES[o], diag[(o, "base_abs_git")], diag[(o, "head")], "interleaved 3-way")
            for o in common_ops],
    }

    digest_check = {}
    for o in common_ops:
        db, dh = digests[(o, "base")], digests[(o, "head")]
        digest_check[AB_NAMES[o]] = db == dh and len(db) == 1
    iso_digest_check = {}
    for key, (bare_op, sg_op, label) in ISO_REF.items():
        db, dh = iso_digests[bare_op], iso_digests[sg_op]
        iso_digest_check[label] = db == dh and len(db) == 1
    diag_digest_check = {}
    for o in common_ops:
        ds = [diag_digests[(o, v)] for v in variants]
        diag_digest_check[AB_NAMES[o]] = all(d == ds[0] for d in ds) and len(ds[0]) == 1
    bad = [k for chk in (digest_check, iso_digest_check, diag_digest_check) for k, v in chk.items() if not v]
    valid = not bad

    v_base, v_head = versions["base"], versions["head"]
    if v_base == v_head:
        print(f"WARNING: both trees report ctx.__version__ == {v_base!r}; are --base-src and --head-src "
              "really two different releases?", file=sys.stderr)

    # ------------------------------------------------------------------ raw + summary
    for k in ("base", "head"):
        arm_variants = ("base", "base_abs_git") if k == "base" else ("head",)
        raw = {"arm": k, "ctx_file": ctx_files[k], "ctx_version": versions[k],
               "samples_ns": {o: samples[(o, k)] for o in common_ops},
               "digests": {o: sorted(digests[(o, k)]) for o in common_ops},
               "diagnostic_samples_ns": {v: {o: diag[(o, v)] for o in common_ops} for v in arm_variants}}
        if k == "head":
            raw["isolation_samples_ns"] = iso
        with open(os.path.join(out_dir, f"{k}.json"), "w") as f:
            json.dump(raw, f, indent=1)

    summary = {
        "probe": NAME, "valid": valid, "rows": rows,
        "ctx_files": ctx_files,
        "ctx_versions": versions,
        "versions_equal": v_base == v_head,
        "environment": env_info,
        "inputs": {
            "seed": SEED, "commits": info["commits"], "tracked_files": info["tracked_files"], "dirs": N_DIRS,
            "repo_head": info["head"],
            "repo_state": "5 modified tracked + 5 untracked files (dirty), index refreshed",
            "rel_file": REL_FILE, "samples_per_op_per_arm": a.samples, "iso_samples_per_variant": a.iso_samples,
            "warmups_discarded": a.warmups,
            "pair_order": "op order shuffled per round (fixed seed); arm that goes first alternates every round",
            "verdict_rule": "noise_floor = max over both arms of max(|median(first half) - median(second half)|, "
                            "|median(even-index) - median(odd-index)|); slower/faster only if "
                            "|median(head)-median(base)| > 2*noise_floor; rows are paired by round "
                            "(paired_median_delta, frac_pairs_head_slower)",
            "isolation_rows": "base = bare absolute-path subprocess.run git, head = safegit.run (both in the HEAD worker)",
            "git_by_name_in_worker_is_the_absolute_git": git_by_name_is_same_binary,
            "arm_env": "inherited env minus CTX_*/PYTHON*/XDG_*/GIT_* keys, plus the set documented in the module docstring",
        },
        "digest_equal": digest_check,
        "isolation_digest_equal": iso_digest_check,
        "diagnostic_digest_equal": diag_digest_check,
        "isolation_variants": iso_variants,
        "python_only_us": python_only_us,
        "diagnostics": diagnostics,
        "load_log": load_log,
    }
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1)
    if not valid:
        raise SystemExit(f"INVALID RUN: return-value digests differ between arms/variants for: {bad} "
                         f"(summary written to {os.path.join(out_dir, 'summary.json')} with valid=false)")

    print()
    print_table(rows)
    print("\nPython-only wrapper pieces (us): " + ", ".join(f"{k.split()[-1]} {v}" for k, v in python_only_us.items()))
    print("\nDiagnostic: BASE by name vs BASE absolute git (base = by name, head = absolute)")
    print_table(diagnostics["base_by_name_vs_base_abs_git"])
    print("\nDiagnostic: BASE absolute git vs HEAD (base = BASE abs git, head = HEAD)")
    print_table(diagnostics["base_abs_git_vs_head"])
    print(f"\nwrote {os.path.join(out_dir, 'summary.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
