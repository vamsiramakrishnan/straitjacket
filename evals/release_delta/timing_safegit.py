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
    PYTHONPATH=<that tree's src>, PATH=<dir of sys.executable>:$PATH,
    PYTHONDONTWRITEBYTECODE=1, CTX_SEARCH_ENGINE=python, CTX_MAP_ENGINE=builtin,
    CTX_CODE_ENGINE=ast, a fresh temp CTX_STATE_HOME and HOME per arm, GIT_*
    variables stripped (GIT_CONFIG_GLOBAL=/dev/null kept). Each arm gets a copy of
    one deterministic repo built at run time (random.Random(20240611); 200
    commits, 300 tracked files in 20 dirs, fixed identities and dates, then left
    dirty with 5 modified tracked and 5 untracked files; index refreshed after a
    2.1 s pause). The worker asserts that ctx.__file__ lies under its --src; the
    parent re-checks and records it. The parent process is stdlib-only and never
    imports ctx.

How to run
    git worktree add /path/to/base v1.2.2
    git worktree add /path/to/head v1.3.0
    python evals/release_delta/timing_safegit.py \\
        --base-src /path/to/base/src --head-src /path/to/head/src \\
        --out-dir /path/to/out [--samples N] [--iso-samples N] [--warmups N]
    Writes <out-dir>/timing_safegit/{base,head}.json (raw per-sample ns),
    <out-dir>/timing_safegit/summary.json, and prints the rows. Defaults: 120
    samples per op per arm (A/B and diagnostics), 150 per isolation variant, 15
    discarded warm-ups. Op order is shuffled per round (fixed seed) and the arm
    that goes first alternates every round. Run it alone on a quiet machine: it
    waits (at most 3 minutes, 10 s steps) for the 1-minute load average to fall
    to 1.5 first; the full run takes under a minute.

    Verdict rule (one rule for every row): noise_floor = max over the two arms
    of |median(first half of that arm's samples) - median(second half)|;
    'slower' or 'faster' only if |median(head) - median(base)| > 2 * noise_floor,
    else 'within noise'. For the isolation rows "base" is the bare absolute-path
    git call and "head" is safegit.run, both in the HEAD worker.

Limits
    The A/B rows compare whole trees, not just safegit: BASE and HEAD also differ
    in call-site env handling and surrounding workspace/searchq code, so only the
    isolation and diagnostics rows say where a difference comes from. Effects are
    0.1 to 0.8 ms on 1.5 to 13 ms calls, close to what 120 samples and the
    half-split floor can resolve: 'within noise' means "not resolvable here", and
    rows near the 2x line can flip between runs. The repo and state dirs are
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
import uuid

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


def worker_main(a) -> None:
    from pathlib import Path
    import ctx
    src = os.path.realpath(a.src)
    assert os.path.realpath(ctx.__file__).startswith(src + os.sep), (ctx.__file__, src)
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
        return hashlib.sha256(repr(x).encode()).hexdigest()[:12]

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
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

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
        finally:
            subprocess.run = real_run
        if hasattr(res, "returncode"):
            ok = res.returncode == 0
            d = dg(res.stdout)
        else:
            ok, d = True, dg(res)
        respond({"ns": t1 - t0, "digest": d, "ok": ok})


# --------------------------------------------------------------------------- repo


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
        r = subprocess.run([git, *args], cwd=path, env=e, capture_output=True, timeout=60)
        assert r.returncode == 0, (args, r.stderr)
        return r.stdout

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
    subprocess.run([git, "status", "--porcelain"], cwd=path, env=env, capture_output=True, timeout=60, check=True)
    subprocess.run([git, "update-index", "--refresh", "--really-refresh"], cwd=path, env=env,
                   capture_output=True, timeout=60)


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


def timing_row(name: str, base_ns: list, head_ns: list, label: str = "interleaved") -> dict:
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
    }


def print_table(rows: list) -> None:
    hdr = ("row", "base med", "base p90", "head med", "head p90", "delta ms", "delta %", "floor", "verdict", "n")
    body = [(r["name"], f"{r['base_median']:.3f}", f"{r['base_p90']:.3f}", f"{r['head_median']:.3f}",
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
    def __init__(self, name, src, repo, state, git, token):
        self.name, self.src, self.repo = name, src, repo
        env = dict(os.environ)
        env.update({
            "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", os.defpath),
            "PYTHONPATH": src, "PYTHONDONTWRITEBYTECODE": "1",
            "CTX_SEARCH_ENGINE": "python", "CTX_MAP_ENGINE": "builtin", "CTX_CODE_ENGINE": "ast",
            "CTX_STATE_HOME": state, "HOME": state, "XDG_CONFIG_HOME": os.path.join(state, "xdg"),
            "GIT_CONFIG_GLOBAL": os.devnull, "LANG": "C", "LC_ALL": "C",
        })
        for k in list(env):
            if k.startswith("GIT_") and k != "GIT_CONFIG_GLOBAL":
                del env[k]
        self.env = env
        self.p = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--worker", "--arm", name, "--src", src,
             "--repo", repo, "--git", git, "--token", token],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env, cwd=state)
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

    def call(self, op, abs_git=False):
        self.p.stdin.write(json.dumps({"cmd": "run", "op": op, "abs_git": abs_git}) + "\n")
        self.p.stdin.flush()
        return json.loads(self._readline())

    def close(self):
        try:
            self.p.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
            self.p.stdin.flush()
            self.p.wait(timeout=10)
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


def environment(git: str, stat: str | None, probe_dir: str, load_before, load_after) -> dict:
    def out(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    return {
        "python": sys.version.split()[0], "git": out([git, "--version"]),
        "cpu_count": os.cpu_count(), "platform": platform.platform(),
        "temp_dir_fs_type": out([stat, "-f", "-c", "%T", probe_dir]) if stat else None,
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
    ap.add_argument("--token", help=argparse.SUPPRESS)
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
    for k, s in srcs.items():
        if not os.path.isfile(os.path.join(s, "ctx", "__init__.py")):
            ap.error(f"--{k}-src {s} has no ctx/__init__.py")
    out_dir = os.path.join(os.path.realpath(a.out_dir), NAME)
    os.makedirs(out_dir, exist_ok=True)

    token = "ctxsafegit" + uuid.uuid4().hex
    work = tempfile.mkdtemp(prefix="ctx-timing-safegit-")
    load_log: list = []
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
        arms = {n: Arm(n, s, r, st, git, token) for n, (s, r, st) in cfg.items()}
        ctx_files = {n: arms[n].ready["ctx_file"] for n in arms}
        for n in arms:
            assert os.path.realpath(ctx_files[n]).startswith(srcs[n] + os.sep), (n, ctx_files[n], srcs[n])

        common_ops = list(arms["base"].ready["ops"])
        head_ops = arms["head"].ready["ops"]
        assert common_ops == [o for o in head_ops if o in common_ops]
        assert set(common_ops) == set(AB_NAMES), common_ops
        iso_ops = [o for o in head_ops if o not in common_ops]
        order_rng = random.Random(SEED)

        # ---- A/B: same real function in both trees, interleaved
        samples = {(o, n): [] for o in common_ops for n in arms}
        digests: dict = {}
        for o in common_ops:   # warm-up, discarded
            for _ in range(a.warmups):
                for n in ("base", "head"):
                    arms[n].call(o)
        print(f"A/B: {a.samples} samples x {len(common_ops)} ops x 2 arms", flush=True)
        for i in range(a.samples):
            ops_i = common_ops[:]
            order_rng.shuffle(ops_i)               # op order varies per round
            for o in ops_i:
                pair = ["base", "head"] if i % 2 == 0 else ["head", "base"]   # alternate who goes first
                for n in pair:
                    r = arms[n].call(o)
                    assert r["ok"], (o, n, r)
                    samples[(o, n)].append(r["ns"])
                    digests.setdefault((o, n), set()).add(r["digest"])

        # ---- HEAD-only wrapper isolation (interleaved variants in the one HEAD worker)
        iso = {o: [] for o in iso_ops}
        for o in iso_ops:
            for _ in range(a.warmups):
                arms["head"].call(o)
        print(f"isolation: {a.iso_samples} samples x {len(iso_ops)} variants (HEAD worker)", flush=True)
        for i in range(a.iso_samples):
            ops_i = iso_ops[:]
            order_rng.shuffle(ops_i)
            for o in ops_i:
                r = arms["head"].call(o)
                iso[o].append(r["ns"])

        # ---- diagnostic: BASE by-name git vs BASE absolute git vs HEAD, three-way interleave
        variants = ("base", "base_abs_git", "head")
        diag = {(o, v): [] for o in common_ops for v in variants}
        for o in common_ops:
            for _ in range(a.warmups):
                arms["base"].call(o, abs_git=True)
                arms["base"].call(o)
                arms["head"].call(o)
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
                    assert r["ok"], (o, v, r)
                    diag[(o, v)].append(r["ns"])
        load_after = loadavg()
        git_by_name = {n: arms[n].ready["git_by_name"] for n in arms}
        versions = {n: arms[n].ready["version"] for n in arms}
        env_info = environment(git, stat, fs_dir, load_before, load_after)
    finally:
        for ar in arms.values():
            ar.close()
        kill_by_token(token)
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
             "min_ms": round(min(x) / 1e6, 4), "half_floor_ms": round(half_floor(x) / 1e6, 4)}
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
    if not all(digest_check.values()):
        print("WARNING: return-value digests differ between arms:",
              [k for k, v in digest_check.items() if not v], file=sys.stderr)

    # ------------------------------------------------------------------ raw + summary
    for k in ("base", "head"):
        raw = {"arm": k, "src": srcs[k], "ctx_file": ctx_files[k], "ctx_version": versions[k],
               "samples_ns": {o: samples[(o, k)] for o in common_ops},
               "digests": {o: sorted(digests[(o, k)]) for o in common_ops},
               "diagnostic_samples_ns": {o: diag[(o, "base_abs_git" if k == "base" else "head")] for o in common_ops}}
        if k == "head":
            raw["isolation_samples_ns"] = iso
        with open(os.path.join(out_dir, f"{k}.json"), "w") as f:
            json.dump(raw, f, indent=1)

    summary = {
        "probe": NAME, "rows": rows,
        "ctx_files": ctx_files,
        "environment": env_info,
        "inputs": {
            "seed": SEED, "commits": info["commits"], "tracked_files": info["tracked_files"], "dirs": N_DIRS,
            "repo_head": info["head"],
            "repo_state": "5 modified tracked + 5 untracked files (dirty), index refreshed",
            "rel_file": REL_FILE, "samples_per_op_per_arm": a.samples, "iso_samples_per_variant": a.iso_samples,
            "warmups_discarded": a.warmups,
            "pair_order": "op order shuffled per round (fixed seed); arm that goes first alternates every round",
            "verdict_rule": "noise_floor = max over arms of |median(first half) - median(second half)|; "
                            "slower/faster only if |median(head)-median(base)| > 2*noise_floor",
            "isolation_rows": "base = bare absolute-path subprocess.run git, head = safegit.run (both in the HEAD worker)",
            "git_by_name_in_worker": git_by_name, "git_absolute": git,
            "versions_reported_by_ctx": versions,
        },
        "digest_equal": digest_check,
        "isolation_variants": iso_variants,
        "python_only_us": python_only_us,
        "diagnostics": diagnostics,
        "load_log": load_log,
    }
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1)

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
