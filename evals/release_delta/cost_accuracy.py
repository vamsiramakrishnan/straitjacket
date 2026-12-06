#!/usr/bin/env python3
"""Release-delta eval: cost accuracy of ctx's dollar figures (deterministic).

Question: how wrong are a release's dollar figures for current Claude models, does the
newer tree flag fallback-priced models and long-context gaps, and what happens to the
savings figure `ctx gain` reports?

What it measures, per tree (BASE and HEAD), through each tree's REAL code:
  * ctx.pricing: price_for, cost_usd on session totals, cost_usd_request summed per
    request, price_match (the last two only where the tree has them);
  * ctx.scorecard.compute_scorecard over a wire.jsonl written with the keys that
    proxy._Observer._append_wire writes (the file is written here, not by the proxy);
  * ctx.usage.parse_claude_json + summarize_usage on a synthetic `claude -p` result
    envelope without total_cost_usd, so ctx prices the tokens itself;
  * the real `python -m ctx gain --json` (and text) CLI in a temp git workspace, with
    the model taken from CTX_WINDOW_FILE and 40 seeded telemetry events.
Inputs: two deterministic 60-request usage profiles (typical60: prompt grows 14K -> 64K;
longctx60: 62K -> 208K, most requests over 100K), each priced for opus/sonnet/haiku 5.5
and 4.5. The oracle is a hand computation with no ctx code from HEAD's
<head-src>/ctx/data/model-prices.json (per request: long_context card when the prompt
exceeds its threshold; aggregate: base rates on totals).

How to run (from the repo root, with worktrees of the two release tags):
  git fetch --tags origin
  git worktree add ../sj-v1.2.2 v1.2.2
  git worktree add ../sj-v1.3.0 v1.3.0
  python evals/release_delta/cost_accuracy.py \
      --base-src ../sj-v1.2.2/src --head-src ../sj-v1.3.0/src --out-dir <dir>
Launch it with a Python 3.11+ that has ctx's dependencies installed: the per-arm worker
and the `ctx gain` calls reuse sys.executable. It does not read /proc; the filesystem
type in summary.json comes from GNU `stat -f` and is optional. Outputs:
<out-dir>/cost_accuracy/{base,head}.json (raw per-arm data) and summary.json. The runner
exits non-zero if the two src dirs are the same, if a tree's ctx does not import from
that tree, or if the arms report other than ctx 1.2.2 (base) / 1.3.0 (head); pass
--expect-base-version / --expect-head-version (empty string = skip) for other releases.
Measured runtime on a 4-core VM: about 5 s for the full run (two arms, one run, load average ~3).

Arm environment: os.environ minus every CTX_*, PYTHON*, XDG_* and GIT_* key, then PATH
(the interpreter's directory prepended), PYTHONPATH=<arm src>, PYTHONDONTWRITEBYTECODE=1,
CTX_SEARCH_ENGINE=python, CTX_MAP_ENGINE=builtin, CTX_CODE_ENGINE=ast, and a fresh
CTX_STATE_HOME, HOME, TMPDIR and XDG_{CONFIG,CACHE,DATA,STATE}_HOME under a per-arm temp
dir. Deliberate additions: TMPDIR, LANG passed through if set, and CTX_WINDOW_FILE for the
`ctx gain` calls only. Children run in their own session and are killed as a group on
timeout.

Limits: the oracle reads HEAD's own price table, so HEAD matching it shows the code
applies the table correctly, not that the table matches live list prices. Profiles and
telemetry are synthetic; the gain figure is a bytes/4 token estimate times a price row,
so its change is purely a price-row effect. 1-hour cache writes, batch discounts and
host-reported total_cost_usd are not modelled. All numbers are deterministic (no
tokenizer involved); scorecard est_cost_usd is rounded to 4 decimals by ctx, which makes
a few factors read 0.9999.
"""
import argparse
import signal
import json
import os
import platform
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

NAME = "cost_accuracy"
EXPECT_BASE_VERSION = "1.2.2"
EXPECT_HEAD_VERSION = "1.3.0"
LONG_CONTEXT_BOUNDARY = 100000  # the worker's boundary probe uses 100000/100001
MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5",
          "claude-opus-4-5", "claude-sonnet-4-5", "claude-haiku-4-5"]
SEED = 20261205
PROFILE_NAMES = ("typical60", "longctx60")
UNKNOWN_MODELS = ("claude-nonesuch-9", "acme-model-1")
ARM_TIMEOUT_S = 900
SUB_TIMEOUT_S = 120


def run_group(cmd, cwd, env, timeout, step, check=False, new_session=True):
    """subprocess.run with a timeout that kills what the step started.

    new_session=True (the parent's arm workers and probes): the child leads its own
    process group and the whole group is killed on timeout, failure or exit.
    new_session=False (the worker's own git and ctx gain calls): the child stays in
    the arm worker's group, so the parent's kill of that group on ARM_TIMEOUT_S or
    on an interrupt reaches it too; on timeout only the child itself is killed.
    """
    if not cmd or cmd[0] is None:
        raise SystemExit(f"{step}: executable not found")
    cmd = [str(c) for c in cmd]
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=new_session)

    def kill():
        try:
            if new_session:
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except (ProcessLookupError, PermissionError):
            pass
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill()
        try:  # bounded: a setsid'd grandchild may still hold the pipes open
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            for fh in (proc.stdout, proc.stderr):
                if fh:
                    fh.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        raise SystemExit(f"{step}: timed out after {timeout}s (process killed)")
    except BaseException:
        kill()
        raise
    if new_session:
        kill()  # reap any grandchildren left behind by a normal exit
    if check and proc.returncode != 0:
        raise SystemExit(f"{step}: exit {proc.returncode}\n{err[-1500:]}")
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def under(path, root):
    return Path(path).resolve().is_relative_to(Path(root).resolve())


def rel_to(path, root):
    return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()


def short(m):
    return m[len("claude-"):] if m.startswith("claude-") else m


# =========================================================================
# worker mode: runs inside one arm's subprocess (imports that arm's ctx)
# =========================================================================
def gen_profile(name):
    rng = random.Random(SEED + (0 if name == "typical60" else 1))
    reqs = []
    if name == "typical60":
        prefix = 14000   # system prompt + tools, written once
        reqs.append(dict(input=3, cache_write=prefix, cache_read=0, output=rng.randint(150, 600)))
        for _ in range(59):
            delta = rng.randint(300, 1400)
            reqs.append(dict(input=rng.randint(1, 6), cache_write=delta, cache_read=prefix,
                             output=rng.randint(150, 1800)))
            prefix += delta
    else:  # longctx60: starts at 62K prompt, grows 1.5-3.5K per request
        prefix = 62000
        reqs.append(dict(input=3, cache_write=prefix, cache_read=0, output=rng.randint(150, 600)))
        for _ in range(59):
            delta = rng.randint(1500, 3500)
            reqs.append(dict(input=rng.randint(1, 6), cache_write=delta, cache_read=prefix,
                             output=rng.randint(150, 1800)))
            prefix += delta
    return reqs


def totals(reqs):
    return {k: sum(r[k] for r in reqs) for k in ("input", "cache_read", "cache_write", "output")}


def worker(src, out_path, work_dir):
    src = str(Path(src).resolve())
    sys.path.insert(0, src)
    import ctx  # noqa: E402
    if not under(ctx.__file__, src):
        raise RuntimeError(f"ctx imported from {ctx.__file__}, not under {src}")
    print("ctx.__file__ =", ctx.__file__)
    from ctx import pricing, scorecard, usage  # noqa: E402

    tmp = Path(work_dir)
    state = Path(os.environ["CTX_STATE_HOME"])
    git = shutil.which("git")
    if not git:
        raise SystemExit("git not found on PATH")
    profiles = {n: gen_profile(n) for n in PROFILE_NAMES}

    def wire_record(seq, model, r):
        # keys exactly as proxy._Observer._append_wire writes them
        return {"seq": seq, "path": "/v1/messages", "status": 200, "req_bytes": 4000 + 40 * seq,
                "messages": 2 * seq + 1, "model": model, "blocks": {}, "tools": {"Read": 1},
                "tool_result_top": [], "prefix": {},
                "usage": dict(sorted({"input_tokens": r["input"], "output_tokens": r["output"],
                                      "cache_creation_input_tokens": r["cache_write"],
                                      "cache_read_input_tokens": r["cache_read"]}.items())),
                "ms": {"connect": 1.0, "total": 2000.0, "ttfb": 400.0}, "reused_conn": True}

    def surf_scorecard(model, reqs, tag):
        d = tmp / f"wire-{tag}"
        d.mkdir()
        with (d / "wire.jsonl").open("w") as fh:
            for i, r in enumerate(reqs, 1):
                fh.write(json.dumps(wire_record(i, model, r), sort_keys=True) + "\n")
        sc = scorecard.compute_scorecard(d)
        return {"est_cost_usd": sc["est_cost_usd"], "unpriced_models": sc.get("unpriced_models", "ABSENT")}

    def surf_usage(model, reqs):
        t = totals(reqs)
        env = {"type": "result", "result": "ok", "num_turns": len(reqs),
               "usage": {"input_tokens": t["input"], "output_tokens": t["output"],
                         "cache_creation_input_tokens": t["cache_write"],
                         "cache_read_input_tokens": t["cache_read"]}}  # no total_cost_usd -> ctx prices tokens
        _, au = usage.parse_claude_json(json.dumps(env), model=model)
        summ = usage.summarize_usage([au])
        return {"cost_usd": summ["cost_usd"], "cost_basis": summ["cost_basis"],
                "unpriced_models": summ.get("unpriced_models", "ABSENT"),
                "pricing_caveats": summ.get("pricing_caveats", "ABSENT")}

    def surf_pricing(model, reqs):
        t = totals(reqs)
        out = {"matched": "ABSENT"}
        p = pricing.price_for(model)
        out["price_for"] = {"in": p.input, "out": p.output, "cache_write": p.cache_write,
                            "cache_read": p.cache_read}
        if hasattr(pricing, "price_match"):
            out["matched"] = pricing.price_match(model)[1]
        out["cost_usd_aggregate"] = pricing.cost_usd(t, model)
        if hasattr(pricing, "cost_usd_request"):
            out["cost_usd_per_request_sum"] = sum(
                pricing.cost_usd_request({"input": r["input"], "cache_read": r["cache_read"],
                                          "cache_write": r["cache_write"], "output": r["output"]}, model)
                for r in reqs)
        else:
            out["cost_usd_per_request_sum"] = None
        return out

    # ctx gain: 40 telemetry events, deterministic sizes
    gain_events = []
    g = random.Random(SEED + 7)
    for i in range(40):
        raw = g.randint(60_000, 400_000)
        emitted = int(raw * g.uniform(0.08, 0.25))
        gain_events.append({"ts": time.time() - 60 * i, "op": ["read", "run", "search"][i % 3],
                            "raw_bytes": raw, "emitted_bytes": emitted})
    saved_bytes = sum(e["raw_bytes"] - e["emitted_bytes"] for e in gain_events)
    gain_tokens = saved_bytes // 4  # ctx's own ~4 B/tok heuristic

    def run(cmd, cwd, env, check=False):
        return run_group(cmd, cwd, env, SUB_TIMEOUT_S, f"worker step {' '.join(map(str, cmd[:4]))}",
                         check=check, new_session=False)

    def surf_gain(model):
        ws = tmp / f"ws-{model}"
        ws.mkdir()
        run([git, "init", "-q"], ws, os.environ.copy(), check=True)
        (ws / "a.txt").write_text("x\n")
        win = tmp / f"win-{model}.json"
        win.write_text(json.dumps({"model": model, "window_pct": 10.0}))
        env = dict(os.environ, CTX_WINDOW_FILE=str(win), PYTHONPATH=src, PYTHONDONTWRITEBYTECODE="1")
        # record which ctx the gain subprocesses resolve to (neutral cwd = the workspace)
        cf = run([sys.executable, "-c", "import ctx; print(ctx.__file__)"], ws, env, check=True)
        gain_ctx = cf.stdout.strip()
        if not under(gain_ctx, src):
            raise RuntimeError(f"ctx gain subprocess imported ctx from {gain_ctx}, not under {src}")
        gain_ctx = rel_to(gain_ctx, src)
        cmd = [sys.executable, "-m", "ctx", "gain", "--json"]
        run(cmd, ws, env)  # creates the store (exit 1: no telemetry yet)
        audits = list(state.glob("workspaces/*/audit"))
        audit = max(audits, key=lambda p: p.stat().st_mtime)  # newest = this workspace's
        (audit / "telemetry.jsonl").write_text("".join(json.dumps(e) + "\n" for e in gain_events))
        pr = run(cmd, ws, env)
        if pr.returncode != 0:
            return {"error": pr.stderr[-400:], "ctx_file": gain_ctx}
        doc = json.loads(pr.stdout)
        prt = run([sys.executable, "-m", "ctx", "gain"], ws, env)
        return {"ctx_file": gain_ctx,
                "est_tokens_saved": doc["est_tokens_saved"],
                "est_spend_avoided_usd": doc["est_spend_avoided_usd"],
                "est_spend_avoided_cached_usd": doc["est_spend_avoided_cached_usd"],
                "rate_per_mtok_in": doc["rate_per_mtok_in"],
                "rate_per_mtok_cache_read": doc["rate_per_mtok_cache_read"],
                "model": doc.get("model"),
                "unpriced_models": doc.get("unpriced_models", "ABSENT"),
                "pricing_caveats": doc.get("pricing_caveats", "ABSENT"),
                "text_has_pricing_caveat_line": "pricing caveat" in prt.stdout}

    results = {}
    for pname, reqs in profiles.items():
        for model in MODELS:
            results[f"{pname}/{model}"] = {
                "scorecard": surf_scorecard(model, reqs, f"{pname}-{model}"),
                "usage_summary": surf_usage(model, reqs),
                "pricing": surf_pricing(model, reqs),
            }
    gain = {m: surf_gain(m) for m in MODELS}

    unknown = {}
    for m in UNKNOWN_MODELS:
        pm = pricing.price_match(m)[1] if hasattr(pricing, "price_match") else "ABSENT"
        unknown[m] = {"price_matched": pm,
                      "scorecard_unpriced": surf_scorecard(m, profiles["typical60"][:3], "unk-" + m)["unpriced_models"]}

    boundary = {}
    if hasattr(pricing, "cost_usd_request"):
        for p in (LONG_CONTEXT_BOUNDARY, LONG_CONTEXT_BOUNDARY + 1):
            u = {"input": 0, "cache_read": p, "cache_write": 0, "output": 1000}
            boundary[str(p)] = pricing.cost_usd_request(u, "claude-haiku-5-5")

    out = {"ctx_file": rel_to(ctx.__file__, src), "ctx_version": getattr(ctx, "__version__", None), "seed": SEED,
           "profiles": profiles,
           "gain_inputs": {"events": len(gain_events), "saved_bytes": saved_bytes,
                           "est_tokens_saved": gain_tokens},
           "results": results, "gain": gain, "unknown_models": unknown, "haiku55_boundary": boundary}
    Path(out_path).write_text(json.dumps(out, indent=1, sort_keys=True))
    print("wrote", out_path)


# =========================================================================
# parent mode: stdlib only, never imports ctx
# =========================================================================
class Oracle:
    """Hand computation from the price table, read as plain JSON (no ctx code)."""

    def __init__(self, path):
        with open(path) as fh:
            self.rows = json.load(fh)["models"]

    def row(self, model):
        for r in self.rows:
            m = r["match"]
            if model == m or model.startswith(m + "-"):
                return r
        raise KeyError(model)

    def request(self, model, req):
        r = self.row(model)
        prompt = req["input"] + req["cache_read"] + req["cache_write"]
        lc = r.get("long_context")
        rates = lc if lc and prompt > lc["above_prompt_tokens"] else r
        return (req["input"] * rates["in"] + req["cache_read"] * rates["cache_read"]
                + req["cache_write"] * rates["cache_write"] + req["output"] * rates["out"]) / 1e6

    def aggregate(self, model, tot):
        r = self.row(model)
        return (tot["input"] * r["in"] + tot["cache_read"] * r["cache_read"]
                + tot["cache_write"] * r["cache_write"] + tot["output"] * r["out"]) / 1e6


def factor(x, o):
    return None if x is None or not o else round(x / o, 4)


def arm_env(tmp):
    drop = ("CTX_", "PYTHON", "XDG_", "GIT_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(drop)}
    exe_dir = os.path.dirname(sys.executable)
    env["PATH"] = (exe_dir + os.pathsep + env["PATH"]) if exe_dir and env.get("PATH") else (exe_dir or env.get("PATH", ""))
    xdg = tmp / "xdg"
    env.update({
        "PYTHONDONTWRITEBYTECODE": "1",
        "CTX_SEARCH_ENGINE": "python", "CTX_MAP_ENGINE": "builtin", "CTX_CODE_ENGINE": "ast",
        "CTX_STATE_HOME": str(tmp / "state"), "HOME": str(tmp / "home"), "TMPDIR": str(tmp),
        "XDG_CONFIG_HOME": str(xdg / "config"), "XDG_CACHE_HOME": str(xdg / "cache"),
        "XDG_DATA_HOME": str(xdg / "data"), "XDG_STATE_HOME": str(xdg / "state"),
    })
    return env


def run_arm(arm, src, out_dir):
    src = str(Path(src).resolve())
    tmp = Path(tempfile.mkdtemp(prefix=f"ca-{arm}-"))
    try:
        for d in ("state", "home", "work", "xdg/config", "xdg/cache", "xdg/data", "xdg/state"):
            (tmp / d).mkdir(parents=True)
        env = arm_env(tmp)
        env["PYTHONPATH"] = src
        raw = out_dir / f"{arm}.json"
        p = run_group([sys.executable, str(Path(__file__).resolve()), "--worker",
                       "--src", src, "--raw-out", str(raw), "--work-dir", str(tmp / "work")],
                      str(tmp), env, ARM_TIMEOUT_S, f"{arm} worker")
        if p.returncode != 0:
            raise SystemExit(f"{arm} worker failed ({p.returncode}):\n{p.stdout[-1500:]}\n{p.stderr[-3000:]}")
        with open(raw) as fh:
            data = json.load(fh)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    for model, g in data["gain"].items():
        if "error" in g:
            raise SystemExit(f"{arm}: ctx gain failed for {model}:\n{g['error']}")
    # the worker already verified (absolute paths, in memory) that ctx and every gain
    # subprocess imported from this arm's src; the raw file holds src-relative paths.
    for label, f in [("ctx_file", data["ctx_file"])] + [("gain ctx_file", g.get("ctx_file", "")) for g in data["gain"].values()]:
        if f != "ctx/__init__.py":
            raise SystemExit(f"{arm}: unexpected {label} {f!r} (expected ctx/__init__.py under {src})")
    return data


def environment(tmpbase, load_before, load_after):
    env = {"python": sys.version.split()[0] + " " + platform.python_implementation(),
           "git": None, "cpu_count": os.cpu_count(), "platform": platform.platform(),
           "tmp_fs_type": None, "load_avg_before": load_before, "load_avg_after": load_after}
    git = shutil.which("git")
    if git:
        env["git"] = run_group([git, "--version"], None, None, 30, "git --version").stdout.strip()
    st = shutil.which("stat")
    if st:
        r = run_group([st, "-f", "-c", "%T", tmpbase], None, None, 30, "stat -f")
        env["tmp_fs_type"] = r.stdout.strip() or None
    return env


def need_factor(x, o):
    f = factor(x, o)
    if f is None:
        raise SystemExit(f"cannot compute error factor for value {x!r} vs oracle {o!r}")
    return f


def build_rows(base, head, oracle):
    rows = []
    thr = oracle.row("claude-haiku-5-5")["long_context"]["above_prompt_tokens"]
    if thr != LONG_CONTEXT_BOUNDARY:
        raise SystemExit(f"price table long-context threshold is {thr}, but the boundary probe "
                         f"is built for {LONG_CONTEXT_BOUNDARY}; update LONG_CONTEXT_BOUNDARY and the worker")
    profiles = base["profiles"]
    tot = {n: totals(r) for n, r in profiles.items()}
    o_req = {(n, m): sum(oracle.request(m, r) for r in rs) for n, rs in profiles.items() for m in MODELS}
    o_agg = {(n, m): oracle.aggregate(m, tot[n]) for n in profiles for m in MODELS}

    def sc(arm, n, m):
        return arm["results"][f"{n}/{m}"]["scorecard"]["est_cost_usd"]

    def usd(v):
        return f"${v:.4f}"

    def fac_str(v, o):
        f = v / o
        if abs(f - 1) < 0.005:
            return f"{usd(v)} ({f:.2f}x; raw {factor(v, o)})"
        return f"{usd(v)} ({f:.2f}x too {'high' if f > 1 else 'low'})"

    def change_sc(b, h, o):
        fb, fh = b / o, h / o
        if abs(fb - 1) < 0.005 and abs(fh - 1) < 0.005:
            return "unchanged, already correct"
        if abs(fh - 1) < 0.005:
            return f"{fb:.2f}x {'overcount' if fb > 1 else 'undercount'} -> exact"
        return f"{fb:.2f}x -> {fh:.2f}x"

    def sc_row(label, n, models):
        bs, hs, cs = [], [], []
        for m in models:
            o = o_req[(n, m)]
            b, h = sc(base, n, m), sc(head, n, m)
            bs.append(fac_str(b, o)); hs.append(fac_str(h, o)); cs.append(change_sc(b, h, o))
        name = f"Scorecard est_cost_usd, {label}, " + " / ".join(short(m) for m in models) if len(models) > 1 \
            else f"Scorecard est_cost_usd, {label}, {models[0]}"
        rows.append({"name": name, "unit": "USD / x vs per-request oracle",
                     "base": " / ".join(bs), "head": " / ".join(hs),
                     "change": " / ".join(cs) if len(set(cs)) > 1 else cs[0]})

    over100 = {n: sum(1 for r in rs if r["input"] + r["cache_read"] + r["cache_write"] > thr)
               for n, rs in profiles.items()}
    for m in ("claude-opus-5-5", "claude-opus-4-5", "claude-sonnet-5-5", "claude-haiku-5-5"):
        sc_row("typical60", "typical60", [m])
    sc_row("typical60", "typical60", ["claude-sonnet-4-5", "claude-haiku-4-5"])
    sc_row(f"longctx60 ({over100['longctx60']}/60 requests over {thr // 1000}K)", "longctx60", ["claude-haiku-5-5"])
    sc_row("longctx60", "longctx60", ["claude-opus-5-5", "claude-opus-4-5", "claude-sonnet-5-5"])
    sc_row("longctx60", "longctx60", ["claude-sonnet-4-5", "claude-haiku-4-5"])

    # aggregate pricing.cost_usd error factor per model (typical60 and longctx60)
    for n in PROFILE_NAMES:
        bf = {m: need_factor(base["results"][f"{n}/{m}"]["pricing"]["cost_usd_aggregate"], o_agg[(n, m)]) for m in MODELS}
        hf = {m: need_factor(head["results"][f"{n}/{m}"]["pricing"]["cost_usd_aggregate"], o_agg[(n, m)]) for m in MODELS}
        wrong = sum(1 for m in MODELS[:3] if abs(bf[m] - 1) > 0.005)
        rows.append({
            "name": f"Error factor per model, aggregate pricing.cost_usd vs aggregate oracle, {n}",
            "unit": "x vs correct",
            "base": "; ".join(f"{short(m)} {bf[m]:.2f}x" for m in MODELS),
            "head": "; ".join(f"{short(m)} {hf[m]:.2f}x" for m in MODELS),
            "change": f"{wrong} of 3 current-generation (5.5) models wrong in base; "
                      f"head within 0.005x on {sum(1 for m in MODELS if abs(hf[m] - 1) < 0.005)} of 6"})

    # usage summary on aggregate usage
    for n in ("longctx60", "typical60"):
        m = "claude-haiku-5-5"
        ub = base["results"][f"{n}/{m}"]["usage_summary"]
        uh = head["results"][f"{n}/{m}"]["usage_summary"]
        orq, oag = o_req[(n, m)], o_agg[(n, m)]
        fb, fh = ub["cost_usd"] / orq, uh["cost_usd"] / orq
        cav_b = ub["pricing_caveats"]
        cav_h = uh["pricing_caveats"]
        rows.append({
            "name": f"Usage summary (parse_claude_json + summarize_usage) on {n} {short(m)}",
            "unit": "USD / x vs per-request oracle",
            "base": f"{usd(ub['cost_usd'])} ({fb:.2f}x vs per-request ${orq:.4f}; {ub['cost_usd'] / oag:.2f}x vs aggregate), "
                    + ("no caveat field" if cav_b == "ABSENT" else f"pricing_caveats={cav_b}"),
            "head": f"{usd(uh['cost_usd'])} ({fh:.4f}x of per-request ${orq:.4f}; {uh['cost_usd'] / oag:.2f}x vs aggregate), "
                    f"pricing_caveats={cav_h}",
            "change": (f"{fb:.2f}x over -> {1 / fh:.2f}x under, " if fh < 0.995 else f"{fb:.2f}x over -> exact, ")
                      + ("but now disclosed" if cav_h not in ("ABSENT", [], None) else "not disclosed")})

    # ctx gain
    toks = base["gain_inputs"]["est_tokens_saved"]
    if toks != head["gain_inputs"]["est_tokens_saved"]:
        raise RuntimeError("arms disagree on gain est_tokens_saved")
    go = {m: toks * oracle.row(m)["in"] / 1e6 for m in MODELS}
    gc = {m: toks * oracle.row(m)["cache_read"] / 1e6 for m in MODELS}

    def gv(arm, m, k):
        return arm["gain"][m][k]

    def pct(b, h):
        return f"{(h / b - 1) * 100:+.0f}%"

    def word(r):
        return "inflated" if r > 1.005 else "too low" if r < 0.995 else "exact"

    m = "claude-opus-5-5"
    rows.append({"name": f"ctx gain est_spend_avoided_usd ({toks:,} est tokens saved), {m}",
                 "unit": "USD saved / x vs oracle",
                 "base": f"{usd(gv(base, m, 'est_spend_avoided_usd'))} ({gv(base, m, 'est_spend_avoided_usd') / go[m]:.2f}x {word(gv(base, m, 'est_spend_avoided_usd') / go[m])})",
                 "head": f"{usd(gv(head, m, 'est_spend_avoided_usd'))} ({gv(head, m, 'est_spend_avoided_usd') / go[m]:.2f}x)",
                 "change": f"{pct(gv(base, m, 'est_spend_avoided_usd'), gv(head, m, 'est_spend_avoided_usd'))} reported savings"})
    others = [x for x in MODELS if x != m]
    rows.append({"name": "ctx gain est_spend_avoided_usd, other models", "unit": "USD saved / x vs oracle",
                 "base": "; ".join(f"{short(x)} {usd(gv(base, x, 'est_spend_avoided_usd'))} ({gv(base, x, 'est_spend_avoided_usd') / go[x]:.2f}x)" for x in others),
                 "head": "; ".join(f"{short(x)} {usd(gv(head, x, 'est_spend_avoided_usd'))} ({gv(head, x, 'est_spend_avoided_usd') / go[x]:.2f}x)" for x in others),
                 "change": "; ".join(f"{short(x)} {pct(gv(base, x, 'est_spend_avoided_usd'), gv(head, x, 'est_spend_avoided_usd'))}" for x in others)})
    rows.append({"name": "ctx gain est_spend_avoided_cached_usd (cache-read-rate bound), all models",
                 "unit": "USD saved / x vs oracle",
                 "base": "; ".join(f"{short(x)} {usd(gv(base, x, 'est_spend_avoided_cached_usd'))} ({gv(base, x, 'est_spend_avoided_cached_usd') / gc[x]:.2f}x)" for x in MODELS),
                 "head": "; ".join(f"{short(x)} {usd(gv(head, x, 'est_spend_avoided_cached_usd'))} ({gv(head, x, 'est_spend_avoided_cached_usd') / gc[x]:.2f}x)" for x in MODELS),
                 "change": f"opus-5-5 cache-read bound {gv(base, 'claude-opus-5-5', 'est_spend_avoided_cached_usd') / gc['claude-opus-5-5']:.2f}x -> {gv(head, 'claude-opus-5-5', 'est_spend_avoided_cached_usd') / gc['claude-opus-5-5']:.2f}x"})

    # unpriced_models visibility
    def surfaces(arm):
        s = {"scorecard": [arm["results"][f"typical60/{x}"]["scorecard"]["unpriced_models"] for x in MODELS],
             "usage_summary": [arm["results"][f"typical60/{x}"]["usage_summary"]["unpriced_models"] for x in MODELS],
             "ctx_gain_json": [arm["gain"][x].get("unpriced_models", "ABSENT") for x in MODELS]}
        return s

    def present(arm):
        s = surfaces(arm)
        return [k for k, v in s.items() if any(x != "ABSENT" for x in v)]

    def vis(arm):
        p = present(arm)
        if not p:
            return "absent from scorecard, usage summary and ctx gain JSON; unknown ids: " + \
                   ", ".join(f"{k} matched={v['price_matched']} unpriced={v['scorecard_unpriced']}" for k, v in arm["unknown_models"].items())
        nonempty = sorted({x for v in surfaces(arm).values() for item in v if isinstance(item, list) for x in item})
        return (f"present on {', '.join(p)}; claude models flagged: {nonempty or 'none'}; unknown ids: " +
                ", ".join(f"{k} matched={v['price_matched']} unpriced={v['scorecard_unpriced']}" for k, v in arm["unknown_models"].items()))
    rows.append({"name": "Fallback-priced model visibility (unpriced_models)", "unit": "field present / value",
                 "base": vis(base), "head": vis(head),
                 "change": "no signal -> explicit signal" if not present(base) and present(head) else "unchanged"})

    # long-context caveat visibility
    def caveats(arm):
        out = {}
        for n in PROFILE_NAMES:
            for x in MODELS:
                c = arm["results"][f"{n}/{x}"]["usage_summary"]["pricing_caveats"]
                if c not in ("ABSENT", [], None):
                    out.setdefault(f"usage_summary/{n}", []).extend(c)
        for x in MODELS:
            c = arm["gain"][x].get("pricing_caveats", "ABSENT")
            if c not in ("ABSENT", [], None):
                out.setdefault("ctx_gain_json", []).extend(c)
            if arm["gain"][x].get("text_has_pricing_caveat_line"):
                out.setdefault("ctx_gain_text_line", []).append(x)
        return out

    def cav_str(arm):
        c = caveats(arm)
        if not c:
            return "none (no pricing_caveats field, no caveat line)"
        return "; ".join(f"{k}: {sorted(set(v))}" for k, v in c.items())
    rows.append({"name": "Long-context caveat visibility", "unit": "field present",
                 "base": cav_str(base), "head": cav_str(head),
                 "change": "silent -> named" if not caveats(base) and caveats(head) else "unchanged"})

    # Haiku 5.5 boundary
    hb, bb = head["haiku55_boundary"], base["haiku55_boundary"]
    if hb:
        ob = {p: oracle.request("claude-haiku-5-5", {"input": 0, "cache_read": int(p), "cache_write": 0, "output": 1000}) for p in hb}
        ok = all(abs(hb[p] - ob[p]) < 1e-12 for p in hb)
        rows.append({"name": "Haiku 5.5 boundary check (cost_usd_request, 1,000 output tokens)", "unit": "USD",
                     "base": "n/a (no per-request API)" if not bb else str(bb),
                     "head": "; ".join(f"prompt {int(p):,} -> ${hb[p]:.8g} (oracle ${ob[p]:.8g})" for p in sorted(hb, key=int))
                             + ("; all match oracle" if ok else "; MISMATCH vs oracle"),
                     "change": f"threshold is strict (> {thr:,}); {thr + 1:,} costs {hb[str(thr + 1)] / hb[str(thr)]:.1f}x {thr:,}"})
    audit = {"rates_per_mtok": {m: {k: oracle.row(m)[k] for k in ("in", "out", "cache_read", "cache_write")} for m in MODELS},
             "long_context_above_prompt_tokens": thr,
             "per_request_usd": {f"{n}/{m}": o_req[(n, m)] for n in profiles for m in MODELS},
             "aggregate_usd": {f"{n}/{m}": o_agg[(n, m)] for n in profiles for m in MODELS},
             "gain_spend_avoided_usd": go, "gain_spend_avoided_cached_usd": gc}
    return rows, audit


def print_table(rows):
    for r in rows:
        print(f"\n* {r['name']}  [{r['unit']}]")
        print(f"    base  : {r['base']}")
        print(f"    head  : {r['head']}")
        print(f"    change: {r['change']}")


def main():
    ap = argparse.ArgumentParser(description="Release-delta eval: cost accuracy (deterministic). "
                                 "Runs BASE and HEAD ctx trees in separate subprocesses.")
    ap.add_argument("--base-src", help="BASE tree's src directory (the one containing ctx/)")
    ap.add_argument("--head-src", help="HEAD tree's src directory")
    ap.add_argument("--out-dir", help="directory to write <out-dir>/cost_accuracy/ into")
    ap.add_argument("--samples", type=int, default=None, help="ignored: this eval is deterministic")
    ap.add_argument("--expect-base-version", default=EXPECT_BASE_VERSION,
                    help="required BASE ctx.__version__ (default %(default)s; '' skips the check)")
    ap.add_argument("--expect-head-version", default=EXPECT_HEAD_VERSION,
                    help="required HEAD ctx.__version__ (default %(default)s; '' skips the check)")
    ap.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--src", help=argparse.SUPPRESS)
    ap.add_argument("--raw-out", help=argparse.SUPPRESS)
    ap.add_argument("--work-dir", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.worker:
        worker(a.src, a.raw_out, a.work_dir)
        return
    if sys.version_info < (3, 11):
        raise SystemExit(f"Python 3.11+ required, running {sys.version.split()[0]}")
    if not (a.base_src and a.head_src and a.out_dir):
        ap.error("--base-src, --head-src and --out-dir are required")
    base_src, head_src = Path(a.base_src).resolve(), Path(a.head_src).resolve()
    if base_src == head_src:
        raise SystemExit(f"--base-src and --head-src resolve to the same directory: {base_src}")
    if not shutil.which("git"):
        raise SystemExit("git not found on PATH (needed for the ctx gain workspaces)")
    prices = head_src / "ctx" / "data" / "model-prices.json"
    if not prices.is_file():
        raise SystemExit(f"oracle price table not found: {prices}")
    out = Path(a.out_dir).resolve() / NAME
    out.mkdir(parents=True, exist_ok=True)
    load_before = list(os.getloadavg()) if hasattr(os, "getloadavg") else None
    base = run_arm("base", base_src, out)
    head = run_arm("head", head_src, out)
    load_after = list(os.getloadavg()) if hasattr(os, "getloadavg") else None
    if base["profiles"] != head["profiles"]:
        raise RuntimeError("arms generated different profiles")
    if base["gain_inputs"] != head["gain_inputs"]:
        raise RuntimeError("arms generated different gain inputs")
    for arm, got, want in (("base", base["ctx_version"], a.expect_base_version),
                           ("head", head["ctx_version"], a.expect_head_version)):
        if want and got != want:
            raise SystemExit(f"{arm} tree reports ctx.__version__ {got!r}, expected {want!r}; "
                             f"wrong worktree? (override with --expect-{arm}-version)")
    if base["ctx_version"] == head["ctx_version"]:
        print(f"WARNING: both trees report ctx.__version__ {base['ctx_version']!r}", file=sys.stderr)
    rows, oracle_audit = build_rows(base, head, Oracle(prices))
    summary = {
        "probe": NAME, "rows": rows,
        "ctx_files": {"base": base["ctx_file"], "head": head["ctx_file"]},
        "ctx_versions": {"base": base["ctx_version"], "head": head["ctx_version"]},
        "environment": environment(str(out), load_before, load_after),
        "oracle": oracle_audit,
        "inputs": {"seed": SEED, "profile_seeds": {"typical60": SEED, "longctx60": SEED + 1},
                   "gain_event_seed": SEED + 7, "models": MODELS, "requests_per_profile": 60,
                   "profile_totals": {n: totals(r) for n, r in base["profiles"].items()},
                   "profile_cache_read_share": {n: round(totals(r)["cache_read"] / sum(totals(r).values()), 4)
                                                for n, r in base["profiles"].items()},
                   "gain_inputs": base["gain_inputs"],
                   "oracle_prices": "<head-src>/ctx/data/model-prices.json",
                   "ctx_versions": {"base": base["ctx_version"], "head": head["ctx_version"]}},
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    print_table(rows)
    print(f"\nctx_files: {summary['ctx_files']} versions: {summary['ctx_versions']}\nsummary: {out / 'summary.json'}")


if __name__ == "__main__":
    main()
