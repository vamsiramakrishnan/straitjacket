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

How to run
    git worktree add ../sj-v1.2.2 v1.2.2
    git worktree add ../sj-v1.3.0 v1.3.0
    python evals/release_delta/timing_doctor.py \\
        --base-src ../sj-v1.2.2/src --head-src ../sj-v1.3.0/src \\
        --out-dir out [--samples 40]
    Run it alone on an idle machine: it waits (at most 3 minutes) for the
    1-minute load average to drop to 1.5, then runs everything sequentially.
    Output: <out-dir>/timing_doctor/summary.json plus raw per-arm samples.

Method
    3 discarded warm-ups per cell per arm, then --samples (default 40) timed
    runs per cell per arm, interleaved: cell order rotates each iteration and
    the base/head order flips on alternate iterations. One rule for every row:
    noise_floor = max over the two arms of |median(first half of that arm's
    samples) - median(second half)|; verdict is 'slower' or 'faster' only if
    |median(head) - median(base)| > 2 * noise_floor, else 'within noise'.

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


def sh(argv, env, cwd, timeout=60):
    return subprocess.run(argv, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout)


def make_repo(repo: Path, git: str) -> None:
    repo.mkdir(parents=True)
    genv = {
        "PATH": os.path.dirname(git) + os.pathsep + "/usr/bin:/bin",
        "HOME": str(repo.parent),
        "GIT_AUTHOR_NAME": "probe", "GIT_AUTHOR_EMAIL": "probe@example.invalid",
        "GIT_COMMITTER_NAME": "probe", "GIT_COMMITTER_EMAIL": "probe@example.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }
    sh([git, "init", "-q", "."], genv, repo)
    for i in range(1, 6):
        (repo / f"m{i}.py").write_text(f"def f{i}():\n    return {i}\n")
    sh([git, "add", "."], genv, repo)
    r = sh([git, "commit", "-qm", "init"], genv, repo)
    assert r.returncode == 0, r.stderr


def arm_env(src: str, state: Path, home: Path, token: str) -> dict:
    return {
        "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": src,
        "PYTHONDONTWRITEBYTECODE": "1",
        "CTX_SEARCH_ENGINE": "python",
        "CTX_MAP_ENGINE": "builtin",
        "CTX_CODE_ENGINE": "ast",
        "CTX_STATE_HOME": str(state),
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "SJ_EVAL_TOKEN": token,
    }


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


def half_noise(xs):
    """|median(first half) - median(second half)| of one arm's series."""
    h = len(xs) // 2
    return abs(statistics.median(xs[:h]) - statistics.median(xs[-h:]))


def fs_type(path: Path) -> str:
    st = shutil.which("stat")
    if not st:
        return "unknown"
    try:
        r = subprocess.run([st, "-f", "-c", "%T", str(path)], capture_output=True, text=True, timeout=10)
        return r.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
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
    srcs = {"base": os.path.abspath(ns.base_src), "head": os.path.abspath(ns.head_src)}
    out_dir = Path(ns.out_dir).resolve() / NAME
    out_dir.mkdir(parents=True, exist_ok=True)

    py = sys.executable
    git = shutil.which("git")
    if not git:
        sys.exit("git not found on PATH")
    git = os.path.realpath(git) if not os.path.isabs(git) else git
    token = uuid.uuid4().hex

    loadlog: list = []
    wait_for_quiet(loadlog)
    load_before = loadavg1()

    root = Path(tempfile.mkdtemp(prefix="sj-timing-doctor-"))
    try:
        arms: dict = {}
        ctx_files: dict = {}
        for name, src in srcs.items():
            d = root / name
            repo, state, home = d / "repo", d / "state", d / "home"
            state.mkdir(parents=True)
            home.mkdir(parents=True)
            make_repo(repo, git)
            env = arm_env(src, state, home, token)
            r = sh([py, "-c", "import ctx;print(ctx.__file__)"], env, repo)
            f = r.stdout.strip()
            assert r.returncode == 0 and os.path.realpath(f).startswith(os.path.realpath(src) + os.sep), (name, f, r.stderr)
            ctx_files[name] = f
            r = sh([py, "-m", "ctx", "run", "--", py, "-c", RUN_SNIPPET], env, repo)
            assert r.returncode == 0, r.stderr
            handle = None
            for tok in r.stdout.replace("]", " ").split():
                if tok.startswith("run:") and "#" not in tok:
                    handle = tok
                    break
            assert handle, r.stdout[:400]
            arms[name] = {"env": env, "repo": repo, "handle": handle}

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
            r = subprocess.run(argv, env=a["env"], cwd=a["repo"], capture_output=True, text=True, timeout=CMD_TIMEOUT_S)
            return (time.perf_counter_ns() - t0) / 1e6, r

        # --- structural facts: doctor rows per arm (not timed) --------------------
        det: dict = {}
        for arm in arms:
            _, r = once(arm, "doctor_json")
            doc = json.loads(r.stdout)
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
            got[arm] = hashlib.sha256(r.stdout.replace(arms[arm]["handle"], "<HANDLE>").encode()).hexdigest()
        get_output_equal = got["base"] == got["head"]

        # --- warm-ups (discarded) and expected return codes -----------------------
        expected_rc: dict = {}
        for cell in cells:
            for _ in range(WARMUP):
                for arm in ("base", "head"):
                    _, r = once(arm, cell)
                    expected_rc[(arm, cell)] = r.returncode
        for cell in cells:
            assert expected_rc[("base", cell)] == expected_rc[("head", cell)], (cell, expected_rc)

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
                    assert r.returncode == expected_rc[(arm, cell)], (arm, cell, r.returncode, r.stderr[:300])
                    assert r.stdout, (arm, cell)
                    samples[(arm, cell)].append(ms)
                    order.append([it, cell, arm])

        rows = []
        for rname, cell in ROWS:
            bs, hs = samples[("base", cell)], samples[("head", cell)]
            bm, hm = statistics.median(bs), statistics.median(hs)
            floor = max(half_noise(bs), half_noise(hs))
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
                "paired_delta_median_ms": round(statistics.median(h_ - b_ for b_, h_ in zip(bs, hs)), 2),
                "base_min": round(min(bs), 2), "head_min": round(min(hs), 2),
            })

        load_after = loadavg1()
        git_ver = subprocess.run([git, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        summary = {
            "probe": NAME,
            "rows": rows,
            "ctx_files": ctx_files,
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
                {"src_arm": arm, "ctx_file": ctx_files[arm],
                 "samples_ms": {c: samples[(arm, c)] for c in cells}}, indent=1))
        (out_dir / "order.json").write_text(json.dumps(order))
        (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))

        hdr = ["name", "base_med", "base_p90", "head_med", "head_p90", "delta_ms", "delta_pct", "floor", "verdict", "n"]
        table = [hdr] + [[r["name"], r["base_median"], r["base_p90"], r["head_median"], r["head_p90"],
                          r["delta_ms"], r["delta_pct"], r["noise_floor"], r["verdict"], r["samples"]] for r in rows]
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
