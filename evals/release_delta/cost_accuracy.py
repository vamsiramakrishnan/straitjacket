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

How to run (worktrees of the two release tags, then this file from any directory):
  git worktree add /path/to/base v1.2.2
  git worktree add /path/to/head v1.3.0
  python evals/release_delta/cost_accuracy.py \
      --base-src /path/to/base/src --head-src /path/to/head/src --out-dir /path/to/out
Outputs: <out-dir>/cost_accuracy/{base,head}.json (raw per-arm data) and summary.json.

Limits: the oracle reads HEAD's own price table, so HEAD matching it shows the code
applies the table correctly, not that the table matches live list prices. Profiles and
telemetry are synthetic; the gain figure is a bytes/4 token estimate times a price row,
so its change is purely a price-row effect. 1-hour cache writes, batch discounts and
host-reported total_cost_usd are not modelled. All numbers are deterministic (no
tokenizer involved); scorecard est_cost_usd is rounded to 4 decimals by ctx, which makes
a few factors read 0.9999.
"""
import argparse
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
MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5",
          "claude-opus-4-5", "claude-sonnet-4-5", "claude-haiku-4-5"]
SEED = 20261205
PROFILE_NAMES = ("typical60", "longctx60")
UNKNOWN_MODELS = ("claude-nonesuch-9", "acme-model-1")
ARM_TIMEOUT_S = 900
SUB_TIMEOUT_S = 120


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
    assert str(Path(ctx.__file__).resolve()).startswith(src), (ctx.__file__, src)
    print("ctx.__file__ =", ctx.__file__)
    from ctx import pricing, scorecard, usage  # noqa: E402

    tmp = Path(work_dir)
    state = Path(os.environ["CTX_STATE_HOME"])
    git = shutil.which("git")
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
        return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True,
                              timeout=SUB_TIMEOUT_S, check=check)

    def surf_gain(model):
        ws = tmp / f"ws-{model}"
        ws.mkdir()
        run([git, "init", "-q"], ws, os.environ.copy(), check=True)
        (ws / "a.txt").write_text("x\n")
        win = tmp / f"win-{model}.json"
        win.write_text(json.dumps({"model": model, "window_pct": 10.0}))
        env = dict(os.environ, CTX_WINDOW_FILE=str(win), PYTHONPATH=src, PYTHONDONTWRITEBYTECODE="1")
        # record which ctx the gain subprocesses resolve to (neutral cwd = the workspace)
        cf = run([sys.executable, "-c", "import ctx; print(ctx.__file__)"], ws, env)
        cmd = [sys.executable, "-m", "ctx", "gain", "--json"]
        run(cmd, ws, env)  # creates the store (exit 1: no telemetry yet)
        audits = list(state.glob("workspaces/*/audit"))
        audit = max(audits, key=lambda p: p.stat().st_mtime)  # newest = this workspace's
        (audit / "telemetry.jsonl").write_text("".join(json.dumps(e) + "\n" for e in gain_events))
        pr = run(cmd, ws, env)
        if pr.returncode != 0:
            return {"error": pr.stderr[-400:], "ctx_file": cf.stdout.strip()}
        doc = json.loads(pr.stdout)
        prt = run([sys.executable, "-m", "ctx", "gain"], ws, env)
        return {"ctx_file": cf.stdout.strip(),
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
        for p in (100000, 100001):
            u = {"input": 0, "cache_read": p, "cache_write": 0, "output": 1000}
            boundary[str(p)] = pricing.cost_usd_request(u, "claude-haiku-5-5")

    out = {"ctx_file": ctx.__file__, "ctx_version": getattr(ctx, "__version__", None), "seed": SEED,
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
        self.rows = json.load(open(path))["models"]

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


def run_arm(arm, src, out_dir):
    src = str(Path(src).resolve())
    tmp = Path(tempfile.mkdtemp(prefix=f"ca-{arm}-"))
    try:
        (tmp / "state").mkdir()
        (tmp / "home").mkdir()
        (tmp / "work").mkdir()
        env = {
            "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", ""),
            "PYTHONPATH": src,
            "PYTHONDONTWRITEBYTECODE": "1",
            "CTX_SEARCH_ENGINE": "python", "CTX_MAP_ENGINE": "builtin", "CTX_CODE_ENGINE": "ast",
            "CTX_STATE_HOME": str(tmp / "state"), "HOME": str(tmp / "home"),
            "TMPDIR": str(tmp),
        }
        if os.environ.get("LANG"):
            env["LANG"] = os.environ["LANG"]
        raw = out_dir / f"{arm}.json"
        p = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--worker",
                            "--src", src, "--raw-out", str(raw), "--work-dir", str(tmp / "work")],
                           cwd=str(tmp), env=env, capture_output=True, text=True, timeout=ARM_TIMEOUT_S)
        if p.returncode != 0:
            raise SystemExit(f"{arm} worker failed ({p.returncode}):\n{p.stdout[-1500:]}\n{p.stderr[-3000:]}")
        data = json.load(open(raw))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    files = {"ctx_file": data["ctx_file"]}
    for g in data["gain"].values():
        files.setdefault("gain_ctx_files", set()).add(g.get("ctx_file", ""))
    for label, f in [("ctx.__file__", data["ctx_file"])] + [("gain ctx.__file__", x) for x in files["gain_ctx_files"]]:
        assert str(Path(f).resolve()).startswith(src), (arm, label, f, src)
    return data


def environment(tmpbase, load_before, load_after):
    env = {"python": sys.version.split()[0] + " " + platform.python_implementation(),
           "git": None, "cpu_count": os.cpu_count(), "platform": platform.platform(),
           "tmp_fs_type": None, "load_avg_before": load_before, "load_avg_after": load_after}
    git = shutil.which("git")
    if git:
        env["git"] = subprocess.run([git, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    st = shutil.which("stat")
    if st:
        r = subprocess.run([st, "-f", "-c", "%T", tmpbase], capture_output=True, text=True, timeout=30)
        env["tmp_fs_type"] = r.stdout.strip() or None
    return env


def build_rows(base, head, oracle):
    rows = []
    profiles = base["profiles"]
    tot = {n: totals(r) for n, r in profiles.items()}
    o_req = {(n, m): sum(oracle.request(m, r) for r in rs) for n, rs in profiles.items() for m in MODELS}
    o_agg = {(n, m): oracle.aggregate(m, tot[n]) for n in profiles for m in MODELS}

    def sc(arm, n, m):
        return arm["results"][f"{n}/{m}"]["scorecard"]["est_cost_usd"]

    def usd(v):
        return f"${v:.4f}"

    def fac_str(v, o, base_arm):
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
            bs.append(fac_str(b, o, True)); hs.append(fac_str(h, o, False)); cs.append(change_sc(b, h, o))
        name = f"Scorecard est_cost_usd, {label}, " + " / ".join(short(m) for m in models) if len(models) > 1 \
            else f"Scorecard est_cost_usd, {label}, {models[0]}"
        rows.append({"name": name, "unit": "USD / x vs per-request oracle",
                     "base": " / ".join(bs), "head": " / ".join(hs),
                     "change": " / ".join(cs) if len(set(cs)) > 1 else cs[0]})

    over100 = {n: sum(1 for r in rs if r["input"] + r["cache_read"] + r["cache_write"] > 100000)
               for n, rs in profiles.items()}
    for m in ("claude-opus-5-5", "claude-opus-4-5", "claude-sonnet-5-5", "claude-haiku-5-5"):
        sc_row("typical60", "typical60", [m])
    sc_row("typical60", "typical60", ["claude-sonnet-4-5", "claude-haiku-4-5"])
    sc_row(f"longctx60 ({over100['longctx60']}/60 requests over 100K)", "longctx60", ["claude-haiku-5-5"])
    sc_row("longctx60", "longctx60", ["claude-opus-5-5", "claude-opus-4-5", "claude-sonnet-5-5"])
    sc_row("longctx60", "longctx60", ["claude-sonnet-4-5", "claude-haiku-4-5"])

    # aggregate pricing.cost_usd error factor per model (typical60 and longctx60)
    for n in PROFILE_NAMES:
        bf = {m: factor(base["results"][f"{n}/{m}"]["pricing"]["cost_usd_aggregate"], o_agg[(n, m)]) for m in MODELS}
        hf = {m: factor(head["results"][f"{n}/{m}"]["pricing"]["cost_usd_aggregate"], o_agg[(n, m)]) for m in MODELS}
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
    assert toks == head["gain_inputs"]["est_tokens_saved"]
    go = {m: toks * oracle.row(m)["in"] / 1e6 for m in MODELS}
    gc = {m: toks * oracle.row(m)["cache_read"] / 1e6 for m in MODELS}

    def gv(arm, m, k):
        return arm["gain"][m][k]

    def pct(b, h):
        return f"{(h / b - 1) * 100:+.0f}%"

    m = "claude-opus-5-5"
    rows.append({"name": f"ctx gain est_spend_avoided_usd ({toks:,} est tokens saved), {m}",
                 "unit": "USD saved / x vs oracle",
                 "base": f"{usd(gv(base, m, 'est_spend_avoided_usd'))} ({gv(base, m, 'est_spend_avoided_usd') / go[m]:.2f}x inflated)",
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
                     "change": f"threshold is strict (> 100,000); 100,001 costs {hb['100001'] / hb['100000']:.1f}x 100,000"})
    return rows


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
    ap.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--src", help=argparse.SUPPRESS)
    ap.add_argument("--raw-out", help=argparse.SUPPRESS)
    ap.add_argument("--work-dir", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.worker:
        worker(a.src, a.raw_out, a.work_dir)
        return
    if not (a.base_src and a.head_src and a.out_dir):
        ap.error("--base-src, --head-src and --out-dir are required")
    base_src, head_src = Path(a.base_src).resolve(), Path(a.head_src).resolve()
    prices = head_src / "ctx" / "data" / "model-prices.json"
    if not prices.is_file():
        raise SystemExit(f"oracle price table not found: {prices}")
    out = Path(a.out_dir).resolve() / NAME
    out.mkdir(parents=True, exist_ok=True)
    load_before = list(os.getloadavg()) if hasattr(os, "getloadavg") else None
    base = run_arm("base", base_src, out)
    head = run_arm("head", head_src, out)
    load_after = list(os.getloadavg()) if hasattr(os, "getloadavg") else None
    assert base["profiles"] == head["profiles"], "arms generated different profiles"
    assert base["gain_inputs"] == head["gain_inputs"], "arms generated different gain inputs"
    rows = build_rows(base, head, Oracle(prices))
    summary = {
        "probe": NAME, "rows": rows,
        "ctx_files": {"base": base["ctx_file"], "head": head["ctx_file"]},
        "environment": environment(str(out), load_before, load_after),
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
    print(f"\nctx_files: {summary['ctx_files']}\nsummary: {out / 'summary.json'}")


if __name__ == "__main__":
    main()
