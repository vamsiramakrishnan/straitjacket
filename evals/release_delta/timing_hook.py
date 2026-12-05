#!/usr/bin/env python3
"""Release-delta eval (wall clock): ctx hook hot path, two source trees.

What it measures
    Whether the hook hot path got slower or faster between two source trees
    (for example v1.2.2 against v1.3.0). Each timed sample is one fresh process,
    `python -m ctx hook claude-code pre-tool-use|post-tool-use`, with the JSON
    payload on stdin, exactly the way Claude Code runs it. The clock is
    time.perf_counter_ns around subprocess.run, so it includes interpreter
    start (a bare `python -c pass` is reported as a reference floor). Cells:
    PreToolUse Bash `ls -la`; Read of a small file; Read of a 102,000-byte file
    (the guard rewrites it to updatedInput limit=240); Bash `git log` under
    `[guard] steering="deny"`; PostToolUse Bash output of 1 KB (pass-through)
    and of 2x, 10x and 100x the 16,384-byte cap (the output gate fires; a
    6-line ValueError traceback is planted mid-output). Plus the cumulative
    `ctx.hook` line of `python -X importtime -c 'import ctx.hook'`. Module
    counts (sys.modules after `import ctx.hook`; `-X importtime` rows for the
    real entry points) are recorded as context under summary["modules"].
    Two regimes: `nopyc_prescribed` (PYTHONDONTWRITEBYTECODE=1 and no bytecode
    cache for the trees, so every ctx import recompiles from source) and
    `pyc_warm` (the same, plus PYTHONPYCACHEPREFIX=<per-arm dir> primed once by
    compileall outside the timed region, so pycs are only read, as for a
    pip-installed package; nothing is written into either tree).

Real code driven per tree
    The real CLI entry point `python -m ctx hook claude-code <stage>` (ctx.hook
    and everything it imports: ctx.workspace, ctx.toolresult, the output gate,
    ctx.safegit where present) in a fresh process per sample with
    PYTHONPATH=<that tree's src>, PATH=<dir of sys.executable>:$PATH,
    PYTHONDONTWRITEBYTECODE=1, CTX_SEARCH_ENGINE=python, CTX_MAP_ENGINE=builtin,
    CTX_CODE_ENGINE=ast, and a fresh temp CTX_STATE_HOME and HOME and a fresh
    temp git workspace per arm. Each arm's ctx.__file__ and ctx.hook.__file__
    are asserted to lie under that arm's --src (and the cap to be 16384 in
    both). The parent process is stdlib-only and never imports ctx.

How to run
    git worktree add /path/to/base v1.2.2
    git worktree add /path/to/head v1.3.0
    python evals/release_delta/timing_hook.py \\
        --base-src /path/to/base/src --head-src /path/to/head/src \\
        --out-dir /path/to/out [--samples N] [--warmups N] [--regimes ...]
    Writes <out-dir>/timing_hook/{base,head}.json (raw per-sample ns and
    outputs), <out-dir>/timing_hook/summary.json, and prints the rows. Default
    samples are 40 for the pre cells, the 1 KB cell and the import cost, 30 for
    2x, 20 for 10x, 12 for 100x; --samples N overrides all of them (N >= 4).
    Run it alone on a quiet machine: it waits (at most 3 minutes) for the
    1-minute load average to fall to 1.5 before each cell; takes 4-5 minutes.

    Verdict rule (one rule for every row): noise_floor = max over the two arms
    of |median(first half of that arm's samples) - median(second half)|;
    'slower' or 'faster' only if |median(head) - median(base)| > 2 * noise_floor,
    else 'within noise'. A pair order that alternates (base,head / head,base),
    discarded warm-ups, and a fresh session id per sample keep the arms alike.

Limits
    'within noise' means "not resolvable at this sample count", not "no
    difference": a few percent on the 100 ms to 900 ms post cells is below what
    12 to 30 samples can resolve, and absolute medians drift between runs by
    several percent. The nopyc regime depends on the trees holding no usable
    .pyc (a fresh git worktree does; the count found is recorded in inputs).
    Module counts come from single runs, and the first-half/second-half floor
    only sees drift, not variance.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

NAME = "timing_hook"
CAP = 16384  # hook._MAX_TOOL_OUTPUT_BYTES_DEFAULT, asserted equal in both trees
REGIMES = ("nopyc_prescribed", "pyc_warm")
LOAD_LIMIT = 1.5
LOAD_WAIT_MAX_S = 180
LOAD_STEP_S = 10
TIMEOUT_S = 120

TRACE = (
    "Traceback (most recent call last):",
    '  File "/app/svc.py", line 41, in f',
    "    return g(x)",
    '  File "/app/svc.py", line 17, in g',
    "    raise ValueError(x)",
    "ValueError: needle-{seed}",
)

AUTO_TOML = "version = 1\n"
DENY_TOML = 'version = 1\n[guard]\nsteering = "deny"\n'

# cell key, stage, workspace config, default samples
PRE_CELLS = (
    ("pre_bash_ls", "bash_ls", "auto", 40),
    ("pre_read_small", "read_small", "auto", 40),
    ("pre_read_big_rewrite", "read_big_rewrite", "auto", 40),
    ("pre_bash_deny", "bash_deny", "deny", 40),
)
POST_CELLS = (
    ("post_1KB_passthrough", 1, 40, 1024),
    ("post_2x_cap", 2, 30, None),
    ("post_10x_cap", 10, 20, None),
    ("post_100x_cap", 100, 12, None),
)
IMPORT_SAMPLES = 40


# --------------------------------------------------------------------------- helpers


def loadavg() -> list[float]:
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


def med(xs):
    return statistics.median(xs)


def p90(xs):
    s = sorted(xs)
    k = max(0, min(len(s) - 1, int(round(0.9 * (len(s) - 1)))))
    return s[k]


def half_floor(xs) -> float:
    k = len(xs) // 2
    return abs(med(xs[:k]) - med(xs[k:2 * k]))


def timing_row(name: str, base_ns: list, head_ns: list) -> dict:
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
        "name": name, "unit": "ms",
        "base_median": round(mb / ms, 3), "base_p90": round(p90(base_ns) / ms, 3),
        "head_median": round(mh / ms, 3), "head_p90": round(p90(head_ns) / ms, 3),
        "delta_ms": round(delta / ms, 3),
        "delta_pct": round(100.0 * delta / mb, 2) if mb else None,
        "noise_floor": round(floor / ms, 3),
        "verdict": verdict,
        "samples": f"{len(base_ns)} per arm, interleaved",
    }


def tool_path(name: str) -> str:
    p = shutil.which(name)
    if not p:
        raise SystemExit(f"required tool not found on PATH: {name}")
    return os.path.realpath(p)


# --------------------------------------------------------------------------- payloads


def build_post_payload(ws: str, mult: float, seed: str, nbytes: int | None = None) -> bytes:
    """Bash tool result of ~mult*CAP bytes with one planted traceback mid-output."""
    width = len("frame 000001 ok") + 1
    if nbytes is None:
        nbytes = int(CAP * mult)
    n = nbytes // width
    lines = ["frame %06d ok" % i for i in range(1, n + 1)]
    if mult >= 1:
        first = n // 2
        lines[first:first + len(TRACE)] = [t.format(seed=seed) for t in TRACE]
    text = "\n".join(lines) + "\n"
    return json.dumps({
        "hook_event_name": "PostToolUse", "tool_name": "Bash",
        "tool_input": {"command": "python svc.py"}, "cwd": ws,
        "session_id": "post-" + seed,
        "tool_response": {"stdout": text, "stderr": "", "interrupted": False},
    }).encode()


def pre_payload(kind: str, ws: str, sid: str) -> bytes:
    if kind == "bash_ls":
        ti, tool = {"command": "ls -la"}, "Bash"
    elif kind == "read_small":
        ti, tool = {"file_path": os.path.join(ws, "small.txt")}, "Read"
    elif kind == "read_big_rewrite":
        ti, tool = {"file_path": os.path.join(ws, "big.txt")}, "Read"
    elif kind == "bash_deny":
        ti, tool = {"command": "git log"}, "Bash"
    else:
        raise ValueError(kind)
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": ti,
                       "cwd": ws, "session_id": sid}).encode()


def parse_importtime(stderr: str):
    rows = []
    for ln in stderr.splitlines():
        if not ln.startswith("import time:"):
            continue
        parts = ln[len("import time:"):].split("|")
        if len(parts) != 3:
            continue
        try:
            selfus, cum = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        rows.append((selfus, cum, parts[2].strip()))
    return rows


# --------------------------------------------------------------------------- arm


class Arm:
    def __init__(self, name: str, src: str, root: str, py: str, git: str):
        self.name, self.src, self.root, self.py, self.git = name, src, root, py, git
        self.state = os.path.join(root, "state")
        self.pyc_prefix = os.path.join(root, "pyc")
        self.ws: dict[str, str] = {}
        path = os.path.dirname(py) + os.pathsep + os.environ.get("PATH", os.defpath)
        self.env = {
            "PATH": path, "PYTHONPATH": src, "PYTHONDONTWRITEBYTECODE": "1",
            "CTX_SEARCH_ENGINE": "python", "CTX_MAP_ENGINE": "builtin", "CTX_CODE_ENGINE": "ast",
            "CTX_STATE_HOME": self.state, "HOME": self.state, "LANG": "C.UTF-8",
        }
        self.regime_env = {"nopyc_prescribed": dict(self.env),
                           "pyc_warm": dict(self.env, PYTHONPYCACHEPREFIX=self.pyc_prefix)}
        self.cur = self.regime_env["nopyc_prescribed"]

    def reset(self) -> None:
        """Wipe state and recreate every workspace from scratch (outside timing)."""
        shutil.rmtree(self.state, ignore_errors=True)
        os.makedirs(self.state)
        for cfg, toml in (("auto", AUTO_TOML), ("deny", DENY_TOML)):
            d = os.path.join(self.root, "ws-" + cfg)
            shutil.rmtree(d, ignore_errors=True)
            os.makedirs(d)
            with open(os.path.join(d, "ctx.toml"), "w") as f:
                f.write(toml)
            subprocess.run([self.git, "init", "-q", "."], cwd=d, check=True, timeout=30,
                           env=self.env, capture_output=True)
            with open(os.path.join(d, "small.txt"), "w") as f:
                f.write("hello\nworld\n" * 20)
            with open(os.path.join(d, "big.txt"), "w") as f:
                f.write("".join("line %06d some filler text here\n" % i for i in range(3000)))
            self.ws[cfg] = d

    def run(self, stage: str, payload: bytes, cfg: str):
        t0 = time.perf_counter_ns()
        r = subprocess.run([self.py, "-m", "ctx", "hook", "claude-code", stage],
                           input=payload, capture_output=True, env=self.cur,
                           cwd=self.ws[cfg], timeout=TIMEOUT_S)
        return time.perf_counter_ns() - t0, r

    def py_run(self, args, **kw):
        return subprocess.run([self.py, *args], capture_output=True, env=self.cur,
                              cwd=self.ws["auto"], timeout=kw.pop("timeout", 60), **kw)


# --------------------------------------------------------------------------- measurement


def provenance(arm: Arm) -> dict:
    code = ("import ctx, ctx.hook;print(ctx.__file__);print(ctx.hook.__file__);"
            "print(getattr(ctx,'__version__',None));print(ctx.hook._MAX_TOOL_OUTPUT_BYTES_DEFAULT)")
    r = arm.py_run(["-c", code], text=True)
    assert r.returncode == 0, r.stderr[-500:]
    f, hf, ver, cap = r.stdout.split("\n")[:4]
    src = arm.src.rstrip(os.sep) + os.sep
    assert os.path.realpath(f).startswith(src), (arm.name, f, arm.src)
    assert os.path.realpath(hf).startswith(src), (arm.name, hf, arm.src)
    assert int(cap) == CAP, cap
    return {"ctx.__file__": f, "ctx.hook.__file__": hf, "ctx.__version__": ver, "cap_bytes": int(cap)}


def count_pyc(src: str) -> int:
    n = 0
    for _dp, _dn, fns in os.walk(src):
        n += sum(1 for f in fns if f.endswith(".pyc"))
    return n


def prime_pyc(arm: Arm) -> dict:
    penv = {k: v for k, v in arm.regime_env["pyc_warm"].items() if k != "PYTHONDONTWRITEBYTECODE"}
    r = subprocess.run([arm.py, "-m", "compileall", "-q", "-j", "1", arm.src], capture_output=True,
                       text=True, env=penv, cwd=arm.root, timeout=600)
    n = count_pyc(arm.pyc_prefix)
    assert n > 0, f"pyc priming produced no files for {arm.name}: {r.stderr[-300:]}"
    return {"rc": r.returncode, "pyc_files_in_prefix": n, "stderr_tail": r.stderr[-200:]}


def measure_regime(regime: str, arms: dict, a, load_log: list, warm: int) -> dict:
    for arm in arms.values():
        arm.cur = arm.regime_env[regime]
    cells = []  # (key, stage, cfg, n, payload_fn, label_fn)

    def pre(key, kind, cfg, n):
        cells.append((key, "pre-tool-use", cfg, a.samples or n,
                      lambda arm, i, kind=kind, cfg=cfg, key=key: pre_payload(kind, arm.ws[cfg], f"{key}-{i}")))

    def post(key, mult, n, nbytes):
        cells.append((key, "post-tool-use", "auto", a.samples or n,
                      lambda arm, i, mult=mult, key=key, nbytes=nbytes:
                      build_post_payload(arm.ws["auto"], mult, f"{key}-{i}", nbytes)))

    for c in PRE_CELLS:
        pre(*c)
    for c in POST_CELLS:
        post(*c)

    out = {"cells": {}, "import": {}, "modules": {}}
    for key, stage, cfg, n, pf in cells:
        for arm in arms.values():
            arm.reset()
        wait_for_quiet(load_log)
        for w in range(warm):  # discarded warm-ups, sample ids never reused in the timed set
            for arm in arms.values():
                _dt, r = arm.run(stage, pf(arm, 10_000 + w), cfg)
                assert r.returncode == 0, (key, arm.name, r.stderr[-500:])
        samples = {"base": [], "head": []}
        outbytes = {"base": [], "head": []}
        first_out, order = {}, []
        flip = False
        for i in range(n):
            seq = ("head", "base") if flip else ("base", "head")
            flip = not flip
            order.append(seq[0])
            for k in seq:
                arm = arms[k]
                dt, r = arm.run(stage, pf(arm, i), cfg)
                assert r.returncode == 0, (key, k, r.stderr[-500:])
                text = r.stdout.decode()
                json.loads(text.strip().splitlines()[-1])  # valid JSON on the last line
                samples[k].append(dt)
                outbytes[k].append(len(text))
                first_out.setdefault(k, text[:600])
        out["cells"][key] = {
            "stage": stage, "n": n, "samples_ns": samples, "first_arm_per_pair": order,
            "input_bytes_each": len(pf(arms["base"], 0)),
            "stdout_bytes_median": {k: med(v) for k, v in outbytes.items()},
            "first_stdout_head600": first_out,
        }
        print(f"  [{regime}] {key}: base {med(samples['base']) / 1e6:.1f} ms, "
              f"head {med(samples['head']) / 1e6:.1f} ms (n={n})", flush=True)

    # reference: bare interpreter floor, interleaved
    for arm in arms.values():
        arm.py_run(["-c", "pass"])
    bs = {"base": [], "head": []}
    for i in range(a.samples or 40):
        for k in (("base", "head") if i % 2 == 0 else ("head", "base")):
            t0 = time.perf_counter_ns()
            arms[k].py_run(["-c", "pass"], timeout=30)
            bs[k].append(time.perf_counter_ns() - t0)
    out["floor_python_c_pass"] = {"samples_ns": bs}

    # import cost of ctx.hook: cumulative line of -X importtime
    def imp(arm):
        r = arm.py_run(["-X", "importtime", "-c", "import ctx.hook"], text=True)
        assert r.returncode == 0, r.stderr[-400:]
        rows = parse_importtime(r.stderr)
        return [c for (_s, c, nm) in rows if nm == "ctx.hook"][-1], rows

    for arm in arms.values():
        imp(arm)
    wait_for_quiet(load_log)
    isamp = {"base": [], "head": []}
    irows = {}
    for i in range(a.samples or IMPORT_SAMPLES):
        for k in (("base", "head") if i % 2 == 0 else ("head", "base")):
            cum_us, rows = imp(arms[k])
            isamp[k].append(cum_us * 1000)  # us -> ns
            irows[k] = rows
    out["import"] = {"samples_ns": isamp,
                     "top_self_last_run": {k: sorted(((s, nm) for (s, _c, nm) in irows[k]), reverse=True)[:8]
                                           for k in irows}}

    # module counts (context, not timed)
    mods = {}
    for k, arm in arms.items():
        r = arm.py_run(["-c", "import sys,json,ctx.hook;print(json.dumps(sorted(sys.modules)))"], text=True)
        assert r.returncode == 0, r.stderr[-300:]
        mods[k] = set(json.loads(r.stdout))
    out["modules"]["after_import_ctx_hook"] = {
        "base_count": len(mods["base"]), "head_count": len(mods["head"]),
        "only_in_base": sorted(mods["base"] - mods["head"]), "only_in_head": sorted(mods["head"] - mods["base"]),
    }
    entry = {}
    probes = {
        "pre_bash_ls": ("pre-tool-use", "auto", lambda arm: pre_payload("bash_ls", arm.ws["auto"], "mod-1")),
        "pre_bash_deny": ("pre-tool-use", "deny", lambda arm: pre_payload("bash_deny", arm.ws["deny"], "mod-5")),
        "pre_read_big_rewrite": ("pre-tool-use", "auto",
                                 lambda arm: pre_payload("read_big_rewrite", arm.ws["auto"], "mod-2")),
        "post_1KB": ("post-tool-use", "auto", lambda arm: build_post_payload(arm.ws["auto"], 1, "mod-3", 1024)),
        "post_2x": ("post-tool-use", "auto", lambda arm: build_post_payload(arm.ws["auto"], 2, "mod-6")),
        "post_10x": ("post-tool-use", "auto", lambda arm: build_post_payload(arm.ws["auto"], 10, "mod-4")),
    }
    for pn, (stage, cfg, pf) in probes.items():
        per = {}
        for k, arm in arms.items():
            arm.reset()
            r = subprocess.run([arm.py, "-X", "importtime", "-m", "ctx", "hook", "claude-code", stage],
                               input=pf(arm), capture_output=True, env=arm.cur, cwd=arm.ws[cfg],
                               timeout=TIMEOUT_S)
            per[k] = {nm for (_s, _c, nm) in parse_importtime(r.stderr.decode())}
        entry[pn] = {"base_modules": len(per["base"]), "head_modules": len(per["head"]),
                     "only_in_base": sorted(per["base"] - per["head"]),
                     "only_in_head": sorted(per["head"] - per["base"])}
    out["modules"]["entrypoint_importtime_single_run"] = entry
    return out


CELL_NAMES = {
    "pre_bash_ls": "PreToolUse Bash `ls -la` (full process)",
    "pre_read_small": "PreToolUse Read small file",
    "pre_read_big_rewrite": "PreToolUse Read 102 KB file (guard rewrites to updatedInput limit=240)",
    "pre_bash_deny": "PreToolUse Bash `git log` under steering=deny (deny)",
}
IMPORT_NAME = "import ctx.hook, cumulative `ctx.hook` line of -X importtime"


def post_name(key: str, input_bytes: int) -> str:
    label = {"post_1KB_passthrough": "1 KB (pass-through)", "post_2x_cap": "2x cap",
             "post_10x_cap": "10x cap", "post_100x_cap": "100x cap"}[key]
    if key == "post_1KB_passthrough":
        return f"PostToolUse Bash {label}"
    size = f"{input_bytes / 1e6:.2f} MB" if input_bytes >= 1_000_000 else f"{round(input_bytes / 1000)} KB"
    return f"PostToolUse Bash {label} ({size} in)"


def build_rows(res: dict) -> list:
    rows = []
    for regime, r in res.items():
        for key, c in r["cells"].items():
            nm = CELL_NAMES.get(key) or post_name(key, c["input_bytes_each"])
            rows.append(timing_row(f"[{regime}] {nm}", c["samples_ns"]["base"], c["samples_ns"]["head"]))
        s = r["import"]["samples_ns"]
        rows.append(timing_row(f"[{regime}] {IMPORT_NAME}", s["base"], s["head"]))
    return rows


def print_table(rows: list) -> None:
    hdr = ("row", "base med", "base p90", "head med", "head p90", "delta ms", "delta %", "floor", "verdict", "n")
    body = [(r["name"], f"{r['base_median']:.2f}", f"{r['base_p90']:.2f}", f"{r['head_median']:.2f}",
             f"{r['head_p90']:.2f}", f"{r['delta_ms']:+.2f}", f"{r['delta_pct']:+.1f}", f"{r['noise_floor']:.2f}",
             r["verdict"], r["samples"].split(" ")[0]) for r in rows]
    w = [max(len(h), *(len(b[i]) for b in body)) for i, h in enumerate(hdr)]
    for ln in [hdr, *body]:
        print("  ".join(c.ljust(w[i]) if i in (0, 8) else c.rjust(w[i]) for i, c in enumerate(ln)))


def environment(py: str, git: str, stat: str | None, probe_dir: str, load_before, load_after) -> dict:
    def out(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    return {
        "python": out([py, "-V"]) or sys.version.split()[0], "parent_python": sys.version.split()[0],
        "git": out([git, "--version"]), "cpu_count": os.cpu_count(), "platform": platform.platform(),
        "temp_dir_fs_type": out([stat, "-f", "-c", "%T", probe_dir]) if stat else None,
        "loadavg_before": load_before, "loadavg_after": load_after,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Wall-clock timing of the ctx hook hot path: base tree vs head tree.")
    ap.add_argument("--base-src", required=True, help="src dir of the base tree (contains ctx/)")
    ap.add_argument("--head-src", required=True, help="src dir of the head tree (contains ctx/)")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--samples", type=int, default=None,
                    help="override the per-cell sample count (default: 40/40/40/40/40/30/20/12, import 40)")
    ap.add_argument("--warmups", type=int, default=4, help="discarded warm-ups per arm per cell (default 4)")
    ap.add_argument("--regimes", nargs="+", choices=REGIMES, default=list(REGIMES))
    a = ap.parse_args()
    if a.samples is not None and a.samples < 4:
        ap.error("--samples must be >= 4")

    py = sys.executable
    git, stat = tool_path("git"), shutil.which("stat")
    stat = os.path.realpath(stat) if stat else None
    srcs = {"base": os.path.realpath(a.base_src), "head": os.path.realpath(a.head_src)}
    for k, s in srcs.items():
        if not os.path.isfile(os.path.join(s, "ctx", "__init__.py")):
            ap.error(f"--{k}-src {s} has no ctx/__init__.py")
    out_dir = os.path.join(os.path.realpath(a.out_dir), NAME)
    os.makedirs(out_dir, exist_ok=True)

    work = tempfile.mkdtemp(prefix="ctx-timing-hook-")
    load_log: list = []
    try:
        arms = {k: Arm(k, srcs[k], os.path.join(work, k), py, git) for k in srcs}
        for arm in arms.values():
            os.makedirs(arm.root)
            arm.reset()
        wait_for_quiet(load_log)
        load_before = loadavg()
        prov = {k: provenance(arm) for k, arm in arms.items()}
        prime = {k: prime_pyc(arm) for k, arm in arms.items()} if "pyc_warm" in a.regimes else {}
        existing_pyc = {k: count_pyc(s) for k, s in srcs.items()}

        results = {}
        for regime in a.regimes:
            print(f"=== regime {regime}", flush=True)
            results[regime] = measure_regime(regime, arms, a, load_log, a.warmups)
        load_after = loadavg()
    finally:
        shutil.rmtree(work, ignore_errors=True)

    rows = build_rows(results)
    reference = {}
    for regime, r in results.items():
        f = r["floor_python_c_pass"]["samples_ns"]
        reference[regime] = {"python_c_pass_median_ms": {k: round(med(v) / 1e6, 3) for k, v in f.items()}}
    modules = {regime: r["modules"] for regime, r in results.items()}

    for k in ("base", "head"):
        raw = {"arm": k, "src": srcs[k], "provenance": prov[k], "regimes": {
            regime: {"cells": {c: {kk: vv for kk, vv in v.items() if kk != "samples_ns"} | {"samples_ns": v["samples_ns"][k]}
                               for c, v in r["cells"].items()},
                     "import_cumulative_ns": r["import"]["samples_ns"][k],
                     "python_c_pass_ns": r["floor_python_c_pass"]["samples_ns"][k]}
            for regime, r in results.items()}}
        with open(os.path.join(out_dir, f"{k}.json"), "w") as f:
            json.dump(raw, f, indent=1)

    summary = {
        "probe": NAME, "rows": rows,
        "ctx_files": {k: prov[k]["ctx.__file__"] for k in prov},
        "environment": environment(py, git, stat, tempfile.gettempdir(), load_before, load_after),
        "inputs": {
            "regimes": a.regimes, "samples_override": a.samples, "warmups_per_arm_per_cell": a.warmups,
            "default_samples": {**{c[0]: c[3] for c in PRE_CELLS}, **{c[0]: c[2] for c in POST_CELLS},
                                "import_cumulative": IMPORT_SAMPLES},
            "cap_bytes": CAP, "post_command": "python svc.py", "filler": "frame NNNNNN ok",
            "needle": "6-line ValueError traceback planted mid-output, seed carries cell+sample index",
            "pre_deny_cfg": 'ctx.toml [guard] steering = "deny" (command: git log)',
            "pre_read_big_rewrite": "default steering; Read of a 102,000-byte file -> updatedInput limit=240",
            "pair_order": "alternates per iteration (base,head / head,base); no randomness anywhere",
            "verdict_rule": "noise_floor = max over arms of |median(first half) - median(second half)|; "
                            "slower/faster only if |median(head)-median(base)| > 2*noise_floor",
            "src_existing_pyc_files": existing_pyc, "pyc_prime": prime,
            "versions_reported_by_ctx": {k: prov[k]["ctx.__version__"] for k in prov},
        },
        "reference": reference,
        "modules": modules,
        "load_log": load_log,
    }
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1)
    print()
    print_table(rows)
    print(f"\nwrote {os.path.join(out_dir, 'summary.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
