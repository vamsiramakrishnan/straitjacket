#!/usr/bin/env python3
"""Release-delta timing probe: CLI startup, ``ctx doctor`` and two cheap verbs.

What it measures
    Wall-clock time of one full ``python -m ctx <verb>`` process for five cells:
    ``--version``, ``doctor``, ``doctor --json``, ``get <stored run> --lines
    100:140`` and ``q 'search def'``. Doctor is the cell of interest: the newer
    tree may carry extra doctor rows (for example a git hardening row that
    spawns two ``git`` subprocesses), and this shows whether the whole command
    got slower. It also records which doctor rows exist in each tree.

Real code driven per tree
    The ``ctx`` package found under each ``--*-src`` directory (the CLI entry
    point, ``installer.doctor_checks``, the run store behind ``get``, the
    search engine behind ``q``). Each arm runs in its own subprocess with
    PYTHONPATH set to that arm's src, a fresh temp CTX_STATE_HOME and HOME, a
    small deterministic 5-file git repo, and one stored ``ctx run`` of a fixed
    400-line output. The parent process is stdlib-only and never imports ctx.

How to run (from the repo root)
    git fetch --tags origin
    git worktree add ../sj-v1.2.2 v1.2.2
    git worktree add ../sj-v1.3.0 v1.3.0
    python evals/release_delta/timing_doctor.py \\
        --base-src ../sj-v1.2.2/src --head-src ../sj-v1.3.0/src \\
        --out-dir <dir> [--samples 40]
    Launch it with a Python 3.11+ that has ctx's dependencies installed in its
    own site-packages (a virtualenv): the arms reuse sys.executable, but drop
    PYTHON* variables and get a fresh HOME, so packages reachable only through
    PYTHONPATH or a pip --user install are not visible to them. Linux-only where it relies on /proc (leftover
    process cleanup by environment token, load average). Run it alone on an
    idle machine: it waits (at most 3 minutes) for the 1-minute load average
    to drop to 1.5, then runs everything sequentially.
    Output: <out-dir>/timing_doctor/summary.json plus raw per-arm samples and
    the A/B order. summary.json holds no absolute machine paths: ctx is
    recorded as a path relative to each arm's src plus its ctx.__version__.

Arm environment
    Starts from os.environ, drops every key starting with CTX_, PYTHON, XDG_
    or GIT_, then sets PATH (dirname(sys.executable) prepended), PYTHONPATH
    (the arm's src), PYTHONDONTWRITEBYTECODE=1, CTX_SEARCH_ENGINE=python,
    CTX_MAP_ENGINE=builtin, CTX_CODE_ENGINE=ast, and a fresh CTX_STATE_HOME,
    HOME and XDG_{CONFIG,CACHE,DATA,STATE}_HOME under a temp dir. Deliberate
    additions: LANG=C.UTF-8 and SJ_EVAL_TOKEN (a per-run unique marker used
    only to find and kill leftover processes). Every child runs in its own
    session and its process group is killed on timeout or failure.

Method
    3 discarded warm-ups per cell per arm, then --samples (default 40) timed
    runs per cell per arm, interleaved: cell order rotates each iteration and
    the base/head order flips on alternate iterations. One rule for every row:
    noise_floor = the maximum over both arms of BOTH |median(first half) -
    median(second half)| AND |median(even-index samples) - median(odd-index
    samples)|; verdict is 'slower' or 'faster' only if |median(head) -
    median(base)| > 2 * noise_floor, else 'within noise'. Samples are paired
    by round, so each row also reports paired_median_delta (ms) and the
    fraction of rounds where head was slower than base.

Limits
    Doctor runs its failing-state path in both arms (no agent wrapped, as
    ``ctx setup`` is not run), so a healthy workspace is not timed. A
    millisecond-scale cost (two git spawns) inside a ~400 ms command is below
    what this resolves; a 'within noise' verdict does not prove it is free.
    Python bytecode writing is disabled, so absolute times exceed an
    installed wheel's, equally for both arms. Timings drift run to run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

NAME = "timing_doctor"
DEFAULT_SAMPLES = 40
WARMUP = 3
LOAD_LIMIT = 1.5
LOAD_WAIT_MAX_S = 180
LOAD_STEP_S = 10
CMD_TIMEOUT_S = 120
RUN_SNIPPET = "for i in range(400): print('line', i, 'value', i*7)\nprint('ERROR: done')"

# (row name, cell key) in the order of the earlier report.
ROWS = [
    ("ctx --version", "version"),
    ("ctx doctor (text)", "doctor"),
    ("ctx doctor --json", "doctor_json"),
    ("ctx get <stored run> --lines 100:140", "get_run"),
    ("ctx q 'search def'", "q_sites"),
]


def loadavg1() -> float:
    return os.getloadavg()[0]


def wait_for_quiet(log: list) -> None:
    waited = 0
    log.append(f"load1 at start {loadavg1():.2f}")
    while loadavg1() > LOAD_LIMIT and waited < LOAD_WAIT_MAX_S:
        time.sleep(LOAD_STEP_S)
        waited += LOAD_STEP_S
        log.append(f"waited {waited}s load1={loadavg1():.2f}")


def _killpg(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def sh(argv, env, cwd, timeout=60, step="subprocess"):
    """Run argv in its own session; kill the whole process group on timeout/failure."""
    proc = subprocess.Popen(argv, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _killpg(proc)
        try:
            proc.communicate(timeout=10)
        except Exception:
            pass
        raise SystemExit(f"timeout after {timeout}s in step: {step}")
    except BaseException:
        _killpg(proc)
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def make_repo(repo: Path, git: str) -> None:
    repo.mkdir(parents=True)
    genv = {
        "PATH": os.path.dirname(git) + os.pathsep + "/usr/bin:/bin",
        "HOME": str(repo.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "probe", "GIT_AUTHOR_EMAIL": "probe",
        "GIT_COMMITTER_NAME": "probe", "GIT_COMMITTER_EMAIL": "probe",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }
    r = sh([git, "init", "-q", "."], genv, repo, step="git init")
    if r.returncode != 0:
        raise RuntimeError(f"git init failed: {r.stderr[:300]}")
    for i in range(1, 6):
        (repo / f"m{i}.py").write_text(f"def f{i}():\n    return {i}\n")
    r = sh([git, "add", "."], genv, repo, step="git add")
    if r.returncode != 0:
        raise RuntimeError(f"git add failed: {r.stderr[:300]}")
    r = sh([git, "commit", "-qm", "init"], genv, repo, step="git commit")
    if r.returncode != 0:
        raise RuntimeError(f"git commit failed: {r.stderr[:300]}")


DROP_PREFIXES = ("CTX_", "PYTHON", "XDG_", "GIT_")


def arm_env(src: str, state: Path, home: Path, token: str) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(DROP_PREFIXES)}
    path = env.get("PATH") or "/usr/bin:/bin"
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
        "LANG": "C.UTF-8",
        "SJ_EVAL_TOKEN": token,
    })
    return env


def kill_leftovers(token: str) -> None:
    """Kill any process still carrying this run's unique token in its environment."""
    me = os.getpid()
    needle = f"SJ_EVAL_TOKEN={token}".encode()
    for ent in os.listdir("/proc") if os.path.isdir("/proc") else []:
        if not ent.isdigit() or int(ent) == me:
            continue
        try:
            with open(f"/proc/{ent}/environ", "rb") as fh:
                if needle in fh.read().split(b"\0"):
                    os.kill(int(ent), 9)
        except OSError:
            continue


def p90(xs):
    s = sorted(xs)
    return s[min(len(s) - 1, int(round(0.9 * (len(s) - 1))))]


def arm_noise(xs):
    """Max of |median(first half) - median(second half)| and |median(even idx) - median(odd idx)|."""
    h = len(xs) // 2
    halves = abs(statistics.median(xs[:h]) - statistics.median(xs[-h:]))
    parity = abs(statistics.median(xs[0::2]) - statistics.median(xs[1::2]))
    return max(halves, parity)


def fs_type(path: Path) -> str:
    st = shutil.which("stat")
    if not st:
        return "unknown"
    try:
        r = sh([st, "-f", "-c", "%T", str(path)], os.environ.copy(), None, timeout=10, step="stat fs type")
        return r.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError, SystemExit):
        return "unknown"


def main() -> int:
    ap = argparse.ArgumentParser(description="Time CLI startup / ctx doctor / cheap verbs, base vs head.")
    ap.add_argument("--base-src", required=True, help="base tree's src directory (contains ctx/)")
    ap.add_argument("--head-src", required=True, help="head tree's src directory (contains ctx/)")
    ap.add_argument("--out-dir", required=True, help="directory to write <name>/summary.json under")
    ap.add_argument("--samples", type=int, default=DEFAULT_SAMPLES, help=f"timed samples per cell per arm (default {DEFAULT_SAMPLES})")
    ns = ap.parse_args()
    if ns.samples < 4:
        ap.error("--samples must be at least 4")
    if sys.version_info < (3, 11):
        sys.exit("needs Python 3.11+ (launch with an interpreter that has ctx's dependencies)")
    srcs = {"base": os.path.abspath(ns.base_src), "head": os.path.abspath(ns.head_src)}
    if os.path.realpath(srcs["base"]) == os.path.realpath(srcs["head"]):
        sys.exit("--base-src and --head-src resolve to the same directory; nothing to compare")
    for arm_name, src_dir in srcs.items():
        if not os.path.isdir(os.path.join(src_dir, "ctx")):
            sys.exit(f"--{arm_name}-src has no ctx/ package: {ns.base_src if arm_name == 'base' else ns.head_src}")
    out_dir = Path(ns.out_dir).resolve() / NAME
    out_dir.mkdir(parents=True, exist_ok=True)

    py = sys.executable
    git = shutil.which("git")
    if not git:
        sys.exit("git not found on PATH")
    git = os.path.realpath(git)
    token = uuid.uuid4().hex

    loadlog: list = []
    wait_for_quiet(loadlog)
    load_before = loadavg1()

    root = Path(tempfile.mkdtemp(prefix="sj-timing-doctor-"))
    try:
        arms: dict = {}
        ctx_files: dict = {}
        ctx_versions: dict = {}
        for name, src in srcs.items():
            d = root / name
            repo, state, home = d / "repo", d / "state", d / "home"
            state.mkdir(parents=True)
            home.mkdir(parents=True)
            make_repo(repo, git)
            env = arm_env(src, state, home, token)
            r = sh([py, "-c", "import json,ctx;print(json.dumps([ctx.__file__, ctx.__version__]))"], env, repo,
                   step=f"{name}: import ctx")
            if r.returncode != 0:
                raise RuntimeError(f"{name}: import ctx failed: {r.stderr[:300]}")
            f, ver = json.loads(r.stdout.strip().splitlines()[-1])
            real_f, real_src = Path(os.path.realpath(f)), Path(os.path.realpath(src))
            if not real_f.is_relative_to(real_src):
                raise RuntimeError(f"{name}: ctx imported from outside its src: {f} not under {src}")
            ctx_files[name] = real_f.relative_to(real_src).as_posix()
            ctx_versions[name] = ver
            r = sh([py, "-m", "ctx", "run", "--", py, "-c", RUN_SNIPPET], env, repo, step=f"{name}: ctx run")
            if r.returncode != 0:
                raise RuntimeError(f"{name}: ctx run failed: {r.stderr[:300]}")
            handle = None
            for tok in r.stdout.replace("]", " ").split():
                if tok.startswith("run:") and "#" not in tok:
                    handle = tok
                    break
            if not handle:
                raise RuntimeError(f"{name}: no run handle in ctx run output: {r.stdout[:400]}")
            arms[name] = {"env": env, "repo": repo, "handle": handle}

        if ctx_versions["base"] == ctx_versions["head"]:
            print(f"WARNING: both arms report ctx.__version__ {ctx_versions['base']}; the trees may be the same release",
                  file=sys.stderr)

        cells = {
            "version": lambda a: [py, "-m", "ctx", "--version"],
            "doctor": lambda a: [py, "-m", "ctx", "doctor"],
            "doctor_json": lambda a: [py, "-m", "ctx", "doctor", "--json"],
            "get_run": lambda a: [py, "-m", "ctx", "get", a["handle"], "--lines", "100:140"],
            "q_sites": lambda a: [py, "-m", "ctx", "q", "search def"],
        }

        def once(arm: str, cell: str):
            a = arms[arm]
            argv = cells[cell](a)
            t0 = time.perf_counter_ns()
            r = sh(argv, a["env"], a["repo"], timeout=CMD_TIMEOUT_S, step=f"{arm}:{cell}")
            return (time.perf_counter_ns() - t0) / 1e6, r

        # --- structural facts: doctor rows per arm (not timed) --------------------
        det: dict = {}
        for arm in arms:
            _, r = once(arm, "doctor_json")
            try:
                doc = json.loads(r.stdout)
            except ValueError as exc:
                raise RuntimeError(f"{arm}: doctor --json output not JSON (rc {r.returncode}): "
                                   f"{exc}; stderr: {r.stderr[:300]}") from exc
            det[arm] = {c["name"]: (c["detail"], c["ok"]) for c in doc["checks"]}
        b, h = det["base"], det["head"]
        doctor_rows = {
            "base_count": len(b), "head_count": len(h),
            "only_in_head": [n for n in h if n not in b],
            "only_in_base": [n for n in b if n not in h],
            "head_new_row_detail": {n: h[n][0] for n in h if n not in b},
            "detail_changed_in_common_rows": {
                n: {"base": b[n][0], "head": h[n][0]} for n in b if n in h and b[n][0] != h[n][0]
            },
            "failing_rows_base": [n for n, (_, ok) in b.items() if not ok],
            "failing_rows_head": [n for n, (_, ok) in h.items() if not ok],
        }

        # --- input equality for the get cell (handles differ per arm) -------------
        got = {}
        for arm in arms:
            _, r = once(arm, "get_run")
            if r.returncode != 0:
                raise RuntimeError(f"{arm}: ctx get failed (rc {r.returncode}): {r.stderr[:300]}")
            got[arm] = hashlib.sha256(r.stdout.replace(arms[arm]["handle"], "<HANDLE>").encode()).hexdigest()
        get_output_equal = got["base"] == got["head"]
        if not get_output_equal:
            print("WARNING: 'ctx get' output differs between arms after handle substitution", file=sys.stderr)

        # --- warm-ups (discarded) and expected return codes -----------------------
        expected_rc: dict = {}
        for cell in cells:
            for _ in range(WARMUP):
                for arm in ("base", "head"):
                    _, r = once(arm, cell)
                    expected_rc[(arm, cell)] = r.returncode
        for cell in cells:
            if expected_rc[("base", cell)] != expected_rc[("head", cell)]:
                raise RuntimeError(f"return codes differ between arms for {cell}: "
                                   f"base {expected_rc[('base', cell)]} head {expected_rc[('head', cell)]}")

        # --- timed, interleaved ---------------------------------------------------
        samples = {(arm, cell): [] for arm in arms for cell in cells}
        order = []
        cell_names = list(cells)
        for it in range(ns.samples):
            k = it % len(cell_names)
            rot = cell_names[k:] + cell_names[:k]
            pair = ("base", "head") if it % 2 == 0 else ("head", "base")
            for cell in rot:
                for arm in pair:
                    ms, r = once(arm, cell)
                    if r.returncode != expected_rc[(arm, cell)]:
                        raise RuntimeError(f"{arm}:{cell}: return code {r.returncode}, expected "
                                           f"{expected_rc[(arm, cell)]}: {r.stderr[:300]}")
                    if not r.stdout:
                        raise RuntimeError(f"{arm}:{cell}: empty stdout")
                    samples[(arm, cell)].append(ms)
                    order.append([it, cell, arm])

        rows = []
        for rname, cell in ROWS:
            bs, hs = samples[("base", cell)], samples[("head", cell)]
            bm, hm = statistics.median(bs), statistics.median(hs)
            floor = max(arm_noise(bs), arm_noise(hs))
            pair_d = [h_ - b_ for b_, h_ in zip(bs, hs)]
            delta = hm - bm
            if abs(delta) > 2 * floor:
                verdict = "slower" if delta > 0 else "faster"
            else:
                verdict = "within noise"
            rows.append({
                "name": rname, "unit": "ms",
                "base_median": round(bm, 2), "base_p90": round(p90(bs), 2),
                "head_median": round(hm, 2), "head_p90": round(p90(hs), 2),
                "delta_ms": round(delta, 2), "delta_pct": round(delta / bm * 100, 2),
                "noise_floor": round(floor, 2), "verdict": verdict, "samples": len(bs),
                "paired_median_delta": round(statistics.median(pair_d), 2),
                "paired_head_slower_fraction": round(sum(1 for d in pair_d if d > 0) / len(pair_d), 3),
                "base_min": round(min(bs), 2), "head_min": round(min(hs), 2),
            })

        load_after = loadavg1()
        git_ver = sh([git, "--version"], os.environ.copy(), None, timeout=10, step="git --version").stdout.strip()
        summary = {
            "probe": NAME,
            "rows": rows,
            "ctx_files": ctx_files,
            "ctx_versions": ctx_versions,
            "environment": {
                "python": sys.version.split()[0], "git": git_ver, "cpu_count": os.cpu_count(),
                "platform": platform.platform(), "tempdir_fs_type": fs_type(root),
                "load_before": load_before, "load_after": load_after, "load_log": loadlog,
            },
            "inputs": {
                "samples_per_cell_per_arm": ns.samples, "warmup_per_cell_per_arm": WARMUP,
                "repo": "5 tiny .py files, one commit, fixed identity and dates",
                "stored_run_output": RUN_SNIPPET,
                "cells": {c: " ".join(cells[c]({"handle": "<HANDLE>"})[1:]) for c in cells},
                "return_codes": {f"{a}:{c}": rc for (a, c), rc in expected_rc.items()},
                "get_output_identical_modulo_handle": get_output_equal,
                "doctor_rows": doctor_rows,
            },
        }
        for arm in arms:
            (out_dir / f"raw_{arm}.json").write_text(json.dumps(
                {"src_arm": arm, "ctx_file": ctx_files[arm], "ctx_version": ctx_versions[arm],
                 "samples_ms": {c: samples[(arm, c)] for c in cells}}, indent=1))
        (out_dir / "order.json").write_text(json.dumps(order))
        # doctor detail strings can name machine paths (e.g. the 'ctx on PATH' row);
        # replace the known ones with placeholders, longest first, then refuse any left.
        subs = {str(root): "<tmp>", os.path.realpath(str(root)): "<tmp>",
                srcs["base"]: "<base-src>", srcs["head"]: "<head-src>",
                os.path.realpath(srcs["base"]): "<base-src>", os.path.realpath(srcs["head"]): "<head-src>",
                os.path.dirname(os.path.abspath(sys.executable)): "<python-bin>",
                sys.prefix: "<python-prefix>", os.path.expanduser("~"): "<home>"}
        text = json.dumps(summary, indent=2)
        for path in sorted((k for k in subs if k and k != "/"), key=len, reverse=True):
            text = text.replace(path, subs[path])
        leftovers = [k for k in ("/tmp/", "/home/", "/root/", "/Users/", "/private/") if k in text]
        if leftovers:
            raise RuntimeError(f"summary.json would still contain machine paths ({leftovers}); "
                               f"raw files are in {out_dir}")
        (out_dir / "summary.json").write_text(text)

        hdr = ["name", "base_med", "base_p90", "head_med", "head_p90", "delta_ms", "delta_pct", "floor", "paired", "slower_frac", "verdict", "n"]
        table = [hdr] + [[r["name"], r["base_median"], r["base_p90"], r["head_median"], r["head_p90"],
                          r["delta_ms"], r["delta_pct"], r["noise_floor"], r["paired_median_delta"],
                          r["paired_head_slower_fraction"], r["verdict"], r["samples"]] for r in rows]
        w = [max(len(str(x[i])) for x in table) for i in range(len(hdr))]
        for line in table:
            print("  ".join(str(c).ljust(w[i]) for i, c in enumerate(line)))
        print(f"doctor rows: base {doctor_rows['base_count']}, head {doctor_rows['head_count']}, only_in_head {doctor_rows['only_in_head']}")
        print(f"summary: {out_dir / 'summary.json'}")
        return 0
    finally:
        kill_leftovers(token)
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
