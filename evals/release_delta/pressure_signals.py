#!/usr/bin/env python3
"""Release-delta eval: context-pressure signals for 1M-window models.

What it measures
    Which user-visible or model-visible context-pressure signals ctx emits for a
    given (model, prompt size), and how they differ between two source trees
    (for example v1.2.2 against v1.3.0). Prompt sizes are 100K, 180K, 250K,
    400K, 700K and 950K tokens for claude-opus-5-5, claude-sonnet-5-5 and
    claude-haiku-5-5 (real window 1M), a 200K control (claude-sonnet-4-5 at
    100K and 180K) and a beta-header arm (claude-sonnet-5-5 at 250K and 700K
    with beta_1m_header). That is 22 cells per tree. "Spurious" means the
    tree fired a signal while the true window fraction (size / real window) was
    below that signal's own trigger: 70% for statusline, doctor, guard and
    rescue, 80% for the checkpoint advice, 35% for early engagement activation.

Real code driven per tree (one fresh child process per cell, own temp
CTX_STATE_HOME, HOME and git workspace, PYTHONPATH=<that tree's src>)
    ctx.proxy._Observer.record (writes the real window.json), statusline.render,
    installer.doctor_checks ('window telemetry' row), hook._apply_window_pressure,
    hook.classify, the real CLI `python -m ctx hook claude-code pre-tool-use` and
    `post-tool-use`, engagement.note_call / suggestion_cap / filter_digest,
    resolver.resolve_delivery, toolresult._inline_thresholds,
    _retrieval.get._effective_result_tokens, ladders._bucket_pressure,
    `python -m ctx run`, and rescue.RescueState(state_dir, threshold_pct=70).maybe_rescue on
    a deterministic synthetic transcript. The parent process is stdlib-only
    and never imports ctx. Each child checks that ctx.__file__ lies under its
    --src and the parent re-checks it (the absolute paths stay in memory;
    summary.json records ctx files relative to each src plus ctx.__version__).

How to run
    From the repo root:
        git fetch --tags origin
        git worktree add ../sj-v1.2.2 v1.2.2
        git worktree add ../sj-v1.3.0 v1.3.0
        python evals/release_delta/pressure_signals.py \\
            --base-src ../sj-v1.2.2/src --head-src ../sj-v1.3.0/src \\
            --out-dir <dir>
    (remove the worktrees afterwards with git worktree remove ../sj-v1.2.2 etc.)
    Launch it with a Python 3.11+ that has ctx's dependencies installed: every
    child process reuses sys.executable. Linux-only in practice: the host
    tooling it records (stat -f) and the ctx paths it drives assume Linux.
    Writes <out-dir>/pressure_signals/{base,head}.json (raw cells) and
    <out-dir>/pressure_signals/summary.json, and prints the rows. Deterministic:
    there is no --samples. Token figures are ctx's own bytes // 4 heuristic,
    so they are exact and repeatable (no tokenizer is involved). It refuses to
    run if the two --src dirs resolve to the same directory and warns if both
    trees report the same ctx.__version__. Measured runtime: see
    environment.runtime_s in summary.json (about 100 s on a 4-core VM).

Arm environment
    Each cell's process starts from os.environ with every key starting with
    CTX_, PYTHON, XDG_ or GIT_ removed, then sets PATH (the interpreter's bin
    dir prepended), PYTHONPATH=<arm src>, PYTHONDONTWRITEBYTECODE=1,
    CTX_SEARCH_ENGINE=python, CTX_MAP_ENGINE=builtin, CTX_CODE_ENGINE=ast and a
    fresh CTX_STATE_HOME, HOME and XDG_{STATE,CONFIG,DATA,CACHE}_HOME under the
    cell's temp dir. Nothing else is added deliberately. Every subprocess has a
    timeout and runs in its own session; on timeout or failure its process
    group is killed.

Limits
    The 1M "real window" of the three 5.5 models is an input taken from the
    head tree's sourced catalog; this eval cannot verify the vendor figure.
    Each cell is a single-request point sample (no multi-turn latching), and
    the rescue block counts depend on the synthetic transcript shape. Model-
    visible text is approximated from hook outputs, not captured from a host.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROBE = "pressure_signals"
SIZES = [100_000, 180_000, 250_000, 400_000, 700_000, 950_000]
# (model id, REAL window per the head tree's sourced catalog / changelog)
MODELS = [
    ("claude-opus-5-5", 1_000_000),
    ("claude-sonnet-5-5", 1_000_000),
    ("claude-haiku-5-5", 1_000_000),
    ("claude-sonnet-4-5", 200_000),  # control
]
BETA_ARM = [("claude-sonnet-5-5", 1_000_000, 250_000), ("claude-sonnet-5-5", 1_000_000, 700_000)]
RESCUE_PCT = 70.0  # opt-in --rescue-pct value used for the rescue consumer
CELL_TIMEOUT_S = 600
GIT = shutil.which("git") or "git"  # resolved once; children use absolute paths


def est_tokens(text: str) -> int:
    """ctx's own rough estimate everywhere in the guard: bytes // 4."""
    return len(text.encode("utf-8")) // 4


# --------------------------------------------------------------------- parent
def child_env(src: str, tmp: str) -> dict:
    env = dict(os.environ)
    env["PATH"] = os.path.dirname(os.path.abspath(sys.executable)) + os.pathsep + env.get("PATH", "")
    env["PYTHONPATH"] = src
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CTX_SEARCH_ENGINE"] = "python"
    env["CTX_MAP_ENGINE"] = "builtin"
    env["CTX_CODE_ENGINE"] = "ast"
    env["CTX_STATE_HOME"] = os.path.join(tmp, "state")
    env["HOME"] = os.path.join(tmp, "home")
    env["XDG_STATE_HOME"] = os.path.join(tmp, "xdg")
    env["XDG_CONFIG_HOME"] = os.path.join(tmp, "xdgc")
    for k in ("CTX_WINDOW_FILE", "CTX_PRIVATE_LEDGERS_ALL"):
        env.pop(k, None)
    for d in ("state", "home", "xdg", "xdgc"):
        os.makedirs(os.path.join(tmp, d), exist_ok=True)
    return env


def plan_cells() -> list:
    plan = []
    for model, real in MODELS:
        for size in SIZES:
            if size >= real:  # cannot exist: the prompt would not fit the real window
                continue
            plan.append((model, real, size, False))
    # beta-header arm: Claude Code sends anthropic-beta context-1m for [1m] sessions
    for model, real, size in BETA_ARM:
        plan.append((model, real, size, True))
    return plan


def run_arm(label: str, src: str, out_path: Path) -> dict:
    src = os.path.realpath(src)
    cells = []
    ctx_file = None
    for model, real, size, beta in plan_cells():
        tmp = tempfile.mkdtemp(prefix="sjps-")
        try:
            env = child_env(src, tmp)
            cell_out = os.path.join(tmp, "cell.json")
            cmd = [sys.executable, os.path.abspath(__file__), "--child",
                   "--src", src, "--model", model, "--real-window", str(real),
                   "--size", str(size), "--beta", "1" if beta else "0", "--out", cell_out]
            r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=CELL_TIMEOUT_S)
            if r.returncode != 0 or not os.path.exists(cell_out):
                raise SystemExit(f"[{label}] cell failed {model} {size} beta={int(beta)}:\n"
                                 + (r.stderr or r.stdout)[-2000:])
            with open(cell_out) as fh:
                cell = json.load(fh)
            cf = os.path.realpath(cell["ctx_file"])
            if not (cf == src or cf.startswith(src + os.sep)):
                raise SystemExit(f"[{label}] ctx imported from {cf}, not under {src}")
            ctx_file = ctx_file or cf
            cells.append(cell)
            print(f"[{label}] {model} {size:>7} beta={int(beta)} "
                  f"limit={cell['window']['context_limit']} pct={cell['window']['window_pct']}",
                  flush=True)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    doc = {
        "src": src,
        "ctx_file": ctx_file,
        "inputs": {"sizes": SIZES, "models": MODELS, "rescue_pct": RESCUE_PCT,
                   "token_estimate": "utf8 bytes // 4 (ctx's own guard heuristic)"},
        "cells": cells,
    }
    out_path.write_text(json.dumps(doc, indent=1, sort_keys=True))
    return doc


# ------------------------------------------------------------------- analysis
def _key(c: dict) -> tuple:
    return (c["model"], c["size"], c["beta"])


def _n(x) -> str:
    return f"{x:,}" if isinstance(x, int) else str(x)


def _g(x) -> str:
    return f"{x:g}" if isinstance(x, (int, float)) else str(x)


def _norm_cell(c: dict) -> dict:
    """Drop the fields that legitimately differ between trees (control comparison)."""
    d = json.loads(json.dumps(c))
    d.pop("ctx_file", None)
    for k in ("window_known", "window_known_present"):
        d["window"].pop(k, None)
    for k in ("read_12KB_file", "read_86KB_file", "bash_head_n300"):
        d["hook"][k].pop("raw", None)
    for k in ("request_bytes_before", "request_bytes_after"):
        d["rescue"].pop(k, None)
    s = json.dumps(d, sort_keys=True)
    s = re.sub(r"[^\s\"']*sjps-[A-Za-z0-9_]+", "TMP", s)
    return json.loads(s)


def build_rows(B: dict, H: dict) -> list:
    bc, hc = B["cells"], H["cells"]
    hb = {_key(c): c for c in hc}
    bb = {_key(c): c for c in bc}
    one_m = [c for c in bc if c["real_window"] == 1_000_000 and not c["beta"]]
    lt70 = [c for c in one_m if c["true_pct"] < 70]
    lt80 = [c for c in one_m if c["true_pct"] < 80]
    lt35 = [c for c in one_m if c["true_pct"] < 35]
    ge70 = [c for c in one_m if c["true_pct"] >= 70]
    ge80 = [c for c in one_m if c["true_pct"] >= 80]
    OPUS = "claude-opus-5-5"
    models1m = [m for m, r in MODELS if r == 1_000_000]
    rows = []

    def add(name, unit, base, head, change):
        rows.append({"name": name, "unit": unit, "base": base, "head": head, "change": change})

    def pair(c):
        return c, hb[_key(c)]

    def count_row(name, unit, cells, pb, ph=None, note=""):
        """cells where predicate holds in base vs head, over `cells` (base cell list)."""
        ph = ph or pb
        nb = sum(1 for c in cells if pb(c))
        nh = sum(1 for c in cells if ph(hb[_key(c)]))
        add(name, unit, f"{nb} / {len(cells)}", f"{nh} / {len(cells)}", f"{nb} -> {nh}" + note)

    def cell_at(tree, size, model=OPUS):
        return tree[(model, size, False)]

    def same_over_models(fn, size):
        vals = {json.dumps([fn(bb[(m, size, False)]), fn(hb[(m, size, False)])]) for m in models1m}
        return len(vals) == 1

    def seq(fn, tree):
        return " / ".join(_g(fn(cell_at(tree, s))) for s in SIZES)

    # 1. context_limit written to window.json
    lims_b = {c["window"]["context_limit"] for c in one_m}
    lims_h = {c["window"]["context_limit"] for c in (hb[_key(c)] for c in one_m)}
    known_b = {(c["window"]["window_known_present"], c["window"]["window_known"]) for c in one_m}
    known_h = {(hb[_key(c)]["window"]["window_known_present"], hb[_key(c)]["window"]["window_known"])
               for c in one_m}
    describe = lambda ks: ("absent" if ks == {(False, None)} else
                           "true" if ks == {(True, True)} else "mixed")
    if len(lims_b) == 1 and len(lims_h) == 1:
        lb, lh = lims_b.pop(), lims_h.pop()
        add("window.json context_limit for claude-opus-5-5 / sonnet-5-5 / haiku-5-5 (no beta header, no [1m])",
            "tokens", _n(lb), _n(lh),
            f"{lh / lb:.1f}x larger (window_known: {describe(known_b)} -> {describe(known_h)})")
    else:
        add("window.json context_limit for claude-opus-5-5 / sonnet-5-5 / haiku-5-5 (no beta header, no [1m])",
            "tokens", sorted(lims_b), sorted(lims_h), "differs across models")

    # 2. window_pct per size
    pct_b = seq(lambda c: c["window"]["window_pct"], bb)
    pct_h = seq(lambda c: c["window"]["window_pct"], hb)
    ident = all(same_over_models(lambda c: c["window"]["window_pct"], s) for s in SIZES)
    add("window_pct written by proxy for a 1M model at 100K/180K/250K/400K/700K/950K prompt",
        "% (true value: " + "/".join(_g(c["true_pct"]) for c in (cell_at(bb, s) for s in SIZES)) + ")",
        pct_b, pct_h,
        ("identical across the three models; " if ident else "models differ; ")
        + f"{sum(1 for c in one_m if c['window']['window_pct'] > 100)}/{len(one_m)} BASE cells exceed 100%, "
        f"HEAD {sum(1 for c in one_m if hb[_key(c)]['window']['window_pct'] > 100)}/{len(one_m)}")
    count_row("window_pct above 100% cells (three 5.5 models at 100K-950K)", "cells", one_m,
              lambda c: c["window"]["window_pct"] > 100)

    # 3. statusline, doctor, guard
    count_row("Statusline ctx segment (fallback path, no host used_percentage), spurious warning mark",
              "cells with warn mark while true window < 70%", lt70,
              lambda c: c["statusline"]["fallback_warn_mark"])
    sl = lambda t: cell_at(t, 250_000)["statusline"]["fallback_no_host_pct"].split("  ·  ")[1]
    add("Statusline ctx segment text at 250K (claude-opus-5-5)", "text", sl(bb), sl(hb), "-")
    count_row("ctx doctor 'window telemetry' row says 'pressure active'",
              "cells reporting 'pressure active' while true window < 70%", lt70,
              lambda c: "pressure active" in (c["doctor_window_row"] or ""))
    add("ctx doctor 'window telemetry' row at 250K (claude-opus-5-5)", "text",
        cell_at(bb, 250_000)["doctor_window_row"], cell_at(hb, 250_000)["doctor_window_row"], "-")
    count_row("Guard budget tightening (hook._apply_window_pressure) active",
              "cells active while true window < 70%", lt70, lambda c: c["guard_pressure"]["active"])
    gp = lambda c: "/".join(str(c["guard_pressure"][k]) for k in (
        "max_inline_bytes", "max_tool_output_bytes", "session_read_budget_bytes", "head_tail_max"))
    for s in (250_000, 950_000):
        add(f"Guard budgets at {s // 1000}K (claude-opus-5-5): max_inline / max_tool_output / session_read / head_tail",
            "bytes / bytes / bytes / lines", gp(cell_at(bb, s)),
            gp(cell_at(hb, s)), "-")
    count_row("Compaction advice '(consider ctx checkpoint)' appended to guard note",
              "cells with the advice while true window < 80%", lt80,
              lambda c: "checkpoint" in c["guard_pressure"]["note"])
    count_row("Graduated engagement activated early by window_pressure (digests gain 'next:' lines)",
              "cells 'active' after first hook call while true window < 35%", lt35,
              lambda c: c["engagement"]["level_after_first_call"] == "active")

    # 4. resolver
    rb, rh = cell_at(bb, 250_000), cell_at(hb, 250_000)
    rp = lambda c: "success {} / failure {}".format(
        c["resolver_plan"]["success"]["token_budget"], c["resolver_plan"]["failure"]["token_budget"])
    sb, sh = rb["resolver_plan"]["success"]["token_budget"], rh["resolver_plan"]["success"]["token_budget"]
    fb, fh = rb["resolver_plan"]["failure"]["token_budget"], rh["resolver_plan"]["failure"]["token_budget"]
    add("Delivery-plan digest token budget (resolver.resolve_delivery) at 250K", "tokens",
        rp(rb), rp(rh), f"{sh / sb:.1f}x (success) and {fh / fb:.1f}x (failure) larger in HEAD")
    add("Delivery-plan success token budget per size (claude-opus-5-5, 100K..950K)", "tokens",
        seq(lambda c: c["resolver_plan"]["success"]["token_budget"], bb),
        seq(lambda c: c["resolver_plan"]["success"]["token_budget"], hb), "-")
    rn = lambda c: "{} / {}".format(c["ctx_run"]["run_10KB_output"]["tokens_est"],
                                    c["ctx_run"]["run_100KB_output"]["tokens_est"])
    d10 = rh["ctx_run"]["run_10KB_output"]["tokens_est"] - rb["ctx_run"]["run_10KB_output"]["tokens_est"]
    d100 = rh["ctx_run"]["run_100KB_output"]["tokens_est"] - rb["ctx_run"]["run_100KB_output"]["tokens_est"]
    add("Digest size shown by `ctx run` at 250K (10 KB-output / 100 KB-output commands)",
        "model-visible tokens (est)", rn(rb), rn(rh), f"{d10:+d} / {d100:+d} tokens in HEAD")
    add("Digest size shown by `ctx run` at 950K (10 KB-output / 100 KB-output commands)",
        "model-visible tokens (est)", rn(cell_at(bb, 950_000)), rn(cell_at(hb, 950_000)), "-")

    # 5. PostToolUse gate, Read, head
    pt = lambda c: c["hook"]["post_12KB_bash_output"]["model_visible_tokens_est"]
    add("PostToolUse output gate on a 12,000-byte Bash result at 250K (claude-opus-5-5)",
        "model-visible tokens (est) for that result", pt(rb), pt(rh),
        "digest replaces raw result" if pt(rb) < pt(rh) else "-")
    count_row("PostToolUse gate shapes the 12,000-byte Bash result",
              "cells shaped while true window < 70%", lt70,
              lambda c: c["hook"]["post_12KB_bash_output"]["shaped"])
    lim = lambda c: c["hook"]["read_12KB_file"]["limit_rewrite"]
    c180b, c180h = cell_at(bb, 180_000), cell_at(hb, 180_000)
    add("Native Read of a 12,160-byte, 640-line file at 180K (claude-code PreToolUse rewrite)",
        "line limit rewrite",
        f"{lim(c180b)} lines (limit rewritten)" if lim(c180b) else "none (whole file allowed)",
        f"{lim(c180h)} lines (limit rewritten)" if lim(c180h) else "none (whole file allowed)", "-")
    count_row("Native Read of the 12 KB file rewritten to a line limit",
              "cells rewritten while true window < 70%", lt70, lambda c: lim(c) is not None)
    sp = [c for c in lt70 if c["guard_pressure"]["active"]]
    bpl = rb["workspace"]["mid12k_bytes"] // rb["workspace"]["mid12k_lines"]
    cb = [(lim(c) or c["workspace"]["mid12k_lines"]) * bpl // 4 for c in sp]
    ch = [(lim(hb[_key(c)]) or c["workspace"]["mid12k_lines"]) * bpl // 4 for c in sp]
    add("Read content tokens delivered per BASE-spurious cell (12 KB file, bytes//4)",
        "tokens (mean over spurious cells)", _g(round(sum(cb) / len(sp), 1)) if sp else "-",
        _g(round(sum(ch) / len(sp), 1)) if sp else "-",
        f"BASE withholds {(sum(ch) - sum(cb)) // len(sp)} tokens per spurious cell" if sp else "-")
    hd = lambda c: c["hook"]["bash_head_n300"]["permission"]
    add("hook.classify of `head -n 300 big.txt` at 250K", "decision", hd(rb), hd(rh), "-")
    count_row("hook.classify of `head -n 300 big.txt` denied", "cells denied while true window < 70%",
              lt70, lambda c: hd(c) == "deny")

    # 6. retrieval / inline / ladder
    add("Retrieval result budget for `ctx get` (_effective_result_tokens) at 250K", "tokens per call",
        rb["retrieval_result_tokens"], rh["retrieval_result_tokens"],
        f"{rh['retrieval_result_tokens'] / rb['retrieval_result_tokens']:.2f}x larger single-call retrieval in HEAD")
    add("Retrieval result budget per size (claude-opus-5-5, 100K..950K)", "tokens per call",
        seq(lambda c: c["retrieval_result_tokens"], bb), seq(lambda c: c["retrieval_result_tokens"], hb), "-")
    ib = lambda c: c["inline_thresholds"]["bytes"]
    add("Inline threshold bytes for command output (toolresult._inline_thresholds) at 250K", "bytes",
        ib(rb), ib(rh), f"{ib(rh) / ib(rb):.1f}x")
    add("Inline threshold bytes per size (claude-opus-5-5, 100K..950K)", "bytes",
        seq(ib, bb), seq(ib, hb), "-")
    add("ctx ladders 'Window pressure' rung at 250K (claude-opus-5-5)", "rung",
        rb["ladder_rung"], rh["ladder_rung"], "-")
    add("ctx ladders 'Window pressure' rung per size (claude-opus-5-5, 100K..950K)", "rung",
        seq(lambda c: c["ladder_rung"], bb), seq(lambda c: c["ladder_rung"], hb), "-")
    count_row("ctx ladders 'Window pressure' rung not calm", "cells non-calm while true window < 70%",
              lt70, lambda c: c["ladder_rung"] != "calm")

    # 7. rescue
    count_row("Opt-in Tier-1 rescue (--rescue-pct 70) fires on the synthetic transcript",
              "cells fired while true window < 70%", lt70, lambda c: c["rescue"]["fired"])
    add("Rescue blocks elided at 250K (claude-opus-5-5, synthetic transcript)", "tool_result blocks",
        rb["rescue"]["blocks_elided"], rh["rescue"]["blocks_elided"],
        "request bytes {} -> {} in BASE".format(rb["rescue"]["request_bytes_before"],
                                                 rb["rescue"]["request_bytes_after"]))

    # 8. spurious model-visible text
    if sp:
        mean = lambda xs: round(sum(xs) / len(xs), 1)
        add("Spurious model-visible text injected by BASE (mean over BASE-spurious cells)",
            "tokens (est, bytes//4)",
            "Read note {} + head deny reason {} + next: lines {} (only below 35% true, per digest)".format(
                _g(mean([c["hook"]["read_12KB_file"]["model_visible_tokens_est"] for c in sp])),
                _g(mean([c["hook"]["bash_head_n300"]["model_visible_tokens_est"] for c in sp])),
                _g(max([c["engagement"]["next_tokens_per_digest_est"] for c in lt35 if
                        c["engagement"]["level_after_first_call"] == "active"] or [0]))),
            "0", f"over {len(sp)} cells")

    # 9. legitimate signals preserved
    cnt = lambda cells, p: f"{sum(1 for c in cells if p(c))}/{len(cells)}"
    add("Legitimate high-pressure signals (true window >= 70%, cells at 700K/950K)",
        f"signals firing in {len(ge70)} cells",
        "guard {}, statusline mark {}, rescue {}".format(
            cnt(ge70, lambda c: c["guard_pressure"]["active"]),
            cnt(ge70, lambda c: c["statusline"]["fallback_warn_mark"]),
            cnt(ge70, lambda c: c["rescue"]["fired"])),
        "guard {}, statusline mark {}, rescue {}; checkpoint advice {} at >=80%".format(
            cnt([hb[_key(c)] for c in ge70], lambda c: c["guard_pressure"]["active"]),
            cnt([hb[_key(c)] for c in ge70], lambda c: c["statusline"]["fallback_warn_mark"]),
            cnt([hb[_key(c)] for c in ge70], lambda c: c["rescue"]["fired"]),
            cnt([hb[_key(c)] for c in ge80], lambda c: "checkpoint" in c["guard_pressure"]["note"])),
        "no missed warnings in HEAD")

    # 10. controls: 200K model and beta-header arm
    ctrl = [c for c in bc if c["real_window"] == 200_000 or c["beta"]]
    ndiff, detail = 0, []
    for c in ctrl:
        a, b = _norm_cell(c), _norm_cell(hb[_key(c)])
        diffs = [k for k in a if a[k] != b[k]]
        ndiff += 1 if diffs else 0
        detail += [f"{c['model']}@{c['size']}{'+beta' if c['beta'] else ''}:{k}" for k in diffs]
    add("Control: claude-sonnet-4-5 (200K) at 100K/180K, and claude-sonnet-5-5 with beta_1m_header at 250K/700K",
        "cells whose fields differ between trees (after dropping ctx_file and window_known)",
        "-", "-", f"{ndiff} of {len(ctrl)} cells differ" + (" (" + ", ".join(detail) + ")" if detail else ""))
    return rows


# --------------------------------------------------------------------- driver
def _env_info(tmpdir: str) -> dict:
    def run(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip()
        except Exception:  # noqa: BLE001
            return ""
    stat = shutil.which("stat")
    return {
        "python": sys.version.split()[0] + " " + platform.python_implementation(),
        "git": run([GIT, "--version"]),
        "cpu_count": os.cpu_count(),
        "platform": platform.platform(),
        "tempdir_fs_type": run([stat, "-f", "-c", "%T", tmpdir]) if stat else "",
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base-src", help="BASE tree's src dir (e.g. <worktree v1.2.2>/src)")
    ap.add_argument("--head-src", help="HEAD tree's src dir (e.g. <worktree v1.3.0>/src)")
    ap.add_argument("--out-dir", help="output root; raw data and summary go to <out-dir>/pressure_signals/")
    ap.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--src", help=argparse.SUPPRESS)
    ap.add_argument("--out", help=argparse.SUPPRESS)
    ap.add_argument("--model", help=argparse.SUPPRESS)
    ap.add_argument("--real-window", type=int, dest="real_window", help=argparse.SUPPRESS)
    ap.add_argument("--size", type=int, help=argparse.SUPPRESS)
    ap.add_argument("--beta", default="0", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.child:
        child(a)
        return
    if not (a.base_src and a.head_src and a.out_dir):
        ap.error("--base-src, --head-src and --out-dir are required")
    out = Path(a.out_dir).resolve() / PROBE
    out.mkdir(parents=True, exist_ok=True)
    load_before = os.getloadavg()
    t0 = time.time()
    B = run_arm("base", a.base_src, out / "base.json")
    H = run_arm("head", a.head_src, out / "head.json")
    rows = build_rows(B, H)
    env = _env_info(tempfile.gettempdir())
    env["load_average_before"] = [round(x, 2) for x in load_before]
    env["load_average_after"] = [round(x, 2) for x in os.getloadavg()]
    env["runtime_s"] = round(time.time() - t0, 1)
    summary = {
        "probe": PROBE,
        "rows": rows,
        "ctx_files": {"base": B["ctx_file"], "head": H["ctx_file"]},
        "environment": env,
        "inputs": {"sizes": SIZES, "models": MODELS, "beta_arm": BETA_ARM,
                   "rescue_pct": RESCUE_PCT, "token_estimate": B["inputs"]["token_estimate"],
                   "cells_per_tree": len(plan_cells()),
                   "seeds": {"workspace": 1234, "post_tool_output": 99, "ctx_run_small": 5,
                             "ctx_run_big": 6, "rescue_transcript": 2024}},
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    print()
    for r in rows:
        print(r["name"])
        print(f"    unit  : {r['unit']}")
        print(f"    base  : {r['base']}")
        print(f"    head  : {r['head']}")
        print(f"    change: {r['change']}")
    print(f"\nctx_files: {summary['ctx_files']}\nsummary: {out / 'summary.json'}")


# ---------------------------------------------------------------------- child
def make_workspace(root: Path) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run([GIT, "init", "-q", str(root)], check=False, capture_output=True, timeout=60)
    rnd = random.Random(1234)
    words = ["alpha", "beta", "gamma", "delta", "kernel", "buffer", "socket", "parse", "token", "cache"]

    def lines(n, width):
        return "".join(
            f"{i:05d} " + " ".join(rnd.choice(words) for _ in range(width)) + f" {rnd.randrange(10**6)}\n"
            for i in range(n))

    (root / "big.txt").write_text(lines(3000, 8))     # ~ >80 KB
    (root / "mid12k.txt").write_text(
        "".join(f"{i:05d} {rnd.randrange(10**12):012d}\n" for i in range(640)))  # ~12 KB, 640 lines
    (root / "ctx.toml").write_text("")                 # default config
    return {"mid12k_bytes": (root / "mid12k.txt").stat().st_size, "mid12k_lines": 640}


def hook_cli(root: Path, event: str, payload: dict, session="s1") -> dict:
    p = dict(payload)
    p.update({"cwd": str(root), "session_id": session})
    r = subprocess.run([sys.executable, "-m", "ctx", "hook", "claude-code", event],
                       input=json.dumps(p), capture_output=True, text=True, cwd=str(root), timeout=120)
    out = r.stdout.strip()
    try:
        return json.loads(out) if out else {}
    except Exception:  # noqa: BLE001
        return {"_unparsed": out[:500], "_stderr": r.stderr[-300:]}


def model_visible_pre(decision: dict) -> dict:
    h = decision.get("hookSpecificOutput", decision) if isinstance(decision, dict) else {}
    perm = h.get("permissionDecision", "allow" if h or decision == {} else "?")
    reason = h.get("permissionDecisionReason", "") or ""
    ctxt = h.get("additionalContext", "") or ""
    # On deny the reason reaches the model; on allow only additionalContext does.
    visible = ctxt + (reason if perm == "deny" else "")
    ui = h.get("updatedInput") or {}
    return {
        "permission": perm,
        "limit_rewrite": ui.get("limit"),
        "reason": reason,
        "additionalContext": ctxt,
        "model_visible_chars": len(visible),
        "model_visible_tokens_est": est_tokens(visible),
        "window_text_in_visible": "[window" in visible,
        "checkpoint_hint_in_visible": "consider ctx checkpoint" in visible,
        "raw": decision,
    }


def model_visible_post(decision: dict, raw_tokens: int) -> dict:
    h = decision.get("hookSpecificOutput", {}) if isinstance(decision, dict) else {}
    ctxt = h.get("additionalContext", "") or ""
    upd = h.get("updatedToolOutput")
    upd_txt = json.dumps(upd) if upd is not None else ""
    shaped = bool(upd is not None or ctxt)
    vis = ctxt + upd_txt
    return {
        "shaped": shaped,
        "model_visible_chars": len(vis) if shaped else None,
        "model_visible_tokens_est": est_tokens(vis) if shaped else raw_tokens,
        "raw_result_tokens_est": raw_tokens,
        "first_line": ctxt.splitlines()[0][:160] if ctxt else "",
    }


def child(a) -> None:
    src = os.path.realpath(a.src)
    sys.path.insert(0, src)
    import ctx  # noqa: E402
    ctx_file = os.path.realpath(ctx.__file__)
    assert ctx_file.startswith(src + os.sep), (ctx_file, src)
    print("ctx.__file__ =", ctx_file, file=sys.stderr)

    model, size, real = a.model, a.size, a.real_window
    beta = a.beta == "1"
    tmp = Path(os.environ["CTX_STATE_HOME"]).parent
    root = tmp / "ws"
    wsinfo = make_workspace(root)
    cell: dict = {"model": model, "size": size, "beta": beta, "real_window": real,
                  "true_pct": round(100 * size / real, 1), "ctx_file": ctx_file,
                  "workspace": wsinfo}

    # ---- 1. window.json via the real proxy observer ---------------------
    from ctx import proxy
    from ctx.sessiondir import session_reads_dir
    from ctx.proxywindow import read_window_doc, PROXY_SUBDIR
    pdir = Path(session_reads_dir(str(root), PROXY_SUBDIR))
    pdir.mkdir(parents=True, exist_ok=True)
    obs = proxy._Observer(pdir, "ws_probe")
    cache_read = max(0, size - 3000)
    obs.record(path="/v1/messages", status=200,
               req_obs={"model": model, "req_bytes": size * 4, "messages": 10},
               usage={"input_tokens": 3000, "cache_read_input_tokens": cache_read,
                      "cache_creation_input_tokens": 0, "output_tokens": 300},
               beta_1m_header=beta)
    win = read_window_doc(str(root))
    cell["window"] = {k: win.get(k) for k in ("model", "last_input_tokens", "context_limit",
                                               "window_pct", "window_known")}
    cell["window"]["window_known_present"] = "window_known" in win
    pct = win.get("window_pct")
    cell["window"]["inflation_x"] = round(pct / cell["true_pct"], 2) if pct and cell["true_pct"] else None
    thr = 70

    # ---- 2. statusline -------------------------------------------------
    from ctx import statusline
    s_fallback = statusline.render("claude-code", {"model": {"id": model}}, str(root))
    host_pct = cell["true_pct"]
    s_host = statusline.render(
        "claude-code", {"model": {"id": model}, "context_window": {"used_percentage": host_pct}}, str(root))
    cell["statusline"] = {
        "fallback_no_host_pct": s_fallback,
        "fallback_warn_mark": "⚠" in s_fallback,
        "with_host_pct": s_host,
        "with_host_pct_warn_mark": "⚠" in s_host,
    }

    # ---- 3. doctor row -------------------------------------------------
    from ctx.workspace import resolve_workspace
    from ctx import installer
    ws = resolve_workspace(str(root))
    row = [c for c in installer.doctor_checks(ws) if c[0] == "window telemetry"]
    cell["doctor_window_row"] = row[0][2] if row else None

    # ---- 4. hook guard: budget tightening -------------------------------
    from ctx import hook
    pol0 = hook._load_guard_policy(str(root))
    pol1 = hook._apply_window_pressure(pol0, str(root))
    active = pol1 is not pol0 and "_window_note" in pol1
    cell["guard_pressure"] = {
        "active": active,
        "max_inline_bytes": pol1.get("max_inline_bytes"),
        "session_read_budget_bytes": pol1.get("session_read_budget_bytes"),
        "max_tool_output_bytes": pol1.get("max_tool_output_bytes"),
        "head_tail_max": pol1.get("_head_tail_max", hook._HEAD_TAIL_MAX),
        "note": pol1.get("_window_note", ""),
        "calm_max_inline_bytes": pol0.get("max_inline_bytes"),
        "calm_max_tool_output_bytes": pol0.get("max_tool_output_bytes"),
    }

    # ---- 5. hook CLI decisions (what the model/host really gets) -------
    # Bash on Claude Code is allowed natively and shaped at PostToolUse (below);
    # the head/tail line cap is a pre-tool-use decision on the other hosts, so
    # drive the same hook.classify() those hosts' CLI entry calls.
    dec = hook.classify({"tool_name": "Bash", "tool_input": {"command": "head -n 300 big.txt"},
                         "cwd": str(root), "session_id": "s-head"})
    d_head = {"hookSpecificOutput": {
        "permissionDecision": dec.get("decision", "allow"),
        "permissionDecisionReason": dec.get("reason", "")}}
    d_read = hook_cli(root, "pre-tool-use", {
        "hook_event_name": "PreToolUse", "tool_name": "Read",
        "tool_input": {"file_path": str(root / "mid12k.txt")}})
    d_bigread = hook_cli(root, "pre-tool-use", {
        "hook_event_name": "PreToolUse", "tool_name": "Read",
        "tool_input": {"file_path": str(root / "big.txt")}})
    rnd = random.Random(99)
    stdout12k = "".join(f"row {i:04d} " + "".join(rnd.choice("abcdefghij") for _ in range(30)) + "\n"
                        for i in range(300))
    d_post = hook_cli(root, "post-tool-use", {
        "hook_event_name": "PostToolUse", "tool_name": "Bash",
        "tool_input": {"command": "cat table.txt"},
        "tool_response": {"stdout": stdout12k, "stderr": ""}})
    # Same Read decision as a host whose allow-reason / deny-reason reaches the
    # model (no Claude Code updatedInput channel): the raw classify() verdict.
    rd = hook.classify({"tool_name": "Read", "tool_input": {"file_path": str(root / "mid12k.txt")},
                        "cwd": str(root), "session_id": "s-read"})
    rd_reason = (rd.get("reason") or "") + ((rd.get("rewrite") or {}).get("reason") or "")
    cell["classify_read_12KB_generic_host"] = {
        "decision": rd.get("decision", "allow"),
        "reason": rd.get("reason", ""),
        "reason_tokens_est": est_tokens(rd.get("reason", "") or ""),
        "has_window_note": "[window" in rd_reason,
        "has_checkpoint_hint": "consider ctx checkpoint" in rd_reason,
        "has_price_pct_of_window": "% of window" in rd_reason,
    }
    cell["hook"] = {
        "bash_head_n300": model_visible_pre(d_head),
        "read_12KB_file": model_visible_pre(d_read),
        "read_86KB_file": model_visible_pre(d_bigread),
        "post_12KB_bash_output": model_visible_post(d_post, est_tokens(stdout12k)),
        "post_12KB_bytes": len(stdout12k.encode()),
    }

    # ---- 6. engagement (digest affordances) ----------------------------
    from ctx import engagement
    level = engagement.note_call(str(root), mode="auto", activate_after_calls=8, window_pressure_pct=thr)
    st = engagement.read_state(str(root))
    cap = engagement.suggestion_cap(str(root), mode="auto")
    sample = ("[ctx run:abc profile=text/v1]\nexit: 0\nstdout: 900 lines\nsummary:\n  x\n"
              "next:\n  ctx get run:abc#stdout --span a\n  ctx search run:abc '<pattern>' --context 3\n"
              "  ctx get run:abc#stdout --lines 1:40")
    cell["engagement"] = {
        "level_after_first_call": level,
        "activated_by": st.get("activated_by"),
        "suggestion_cap": cap,
        "next_lines_per_digest": engagement.filter_digest(sample, cap).count("\n  ctx "),
        "next_tokens_per_digest_est": est_tokens(engagement.filter_digest(sample, cap))
        - est_tokens(engagement.filter_digest(sample, 0)),
    }

    # ---- 7. resolver / toolresult / retrieval budgets -------------------
    from ctx import resolver
    env_sig = resolver.environment_signals(str(root))
    plans = {}
    for outcome in ("success", "failure"):
        try:
            pl = resolver.resolve_delivery(outcome, "x", contract_rendering={}, session=resolver.SessionState(),
                                           environment=env_sig, config_budgets=ws.config.budgets)
            plans[outcome] = {"mode": pl.mode, "token_budget": pl.token_budget,
                              "reasons": list(getattr(pl, "reasons", ()) or ())}
        except Exception as e:  # noqa: BLE001
            plans[outcome] = {"error": repr(e)}
    cell["resolver_plan"] = plans
    try:
        from ctx import toolresult
        b, l = toolresult._inline_thresholds(ws, "cat notes.txt", False)
        cell["inline_thresholds"] = {"bytes": b, "lines": l}
    except Exception as e:  # noqa: BLE001
        cell["inline_thresholds"] = {"error": repr(e)}
    try:
        from ctx._retrieval import get as rget
        cell["retrieval_result_tokens"] = rget._effective_result_tokens(ws, ws.config.budgets)
    except Exception as e:  # noqa: BLE001
        cell["retrieval_result_tokens"] = {"error": repr(e)}
    try:
        from ctx import ladders
        lad = [l for l in ladders.LADDERS if l.key == "pressure"][0] if hasattr(ladders, "LADDERS") else None
        rungs = lad.rungs if lad else ("calm", "70%", "84%", "floor 1/4")
        cell["ladder_rung"] = ladders._bucket_pressure(pct, rungs)
    except Exception as e:  # noqa: BLE001
        cell["ladder_rung"] = {"error": repr(e)}

    # ---- 8. ctx run: the digest the model reads -------------------------
    env = dict(os.environ)
    prog_small = ("import random;r=random.Random(5)\n"
                  "for i in range(160):print('record',i,''.join(r.choice('abcdefgh') for _ in range(40)))")
    prog_big = ("import random;r=random.Random(6)\n"
                "for i in range(1500):print('entry',i,''.join(r.choice('abcdefgh') for _ in range(60)))")
    runs = {}
    for label, prog in (("run_10KB_output", prog_small), ("run_100KB_output", prog_big)):
        r = subprocess.run([sys.executable, "-m", "ctx", "run", "--", sys.executable, "-c", prog],
                           capture_output=True, text=True, cwd=str(root), env=env, timeout=180)
        txt = r.stdout
        runs[label] = {"rc": r.returncode, "chars": len(txt), "tokens_est": est_tokens(txt),
                       "lines": txt.count("\n"), "has_next_block": "\nnext:" in txt,
                       "mentions_window": "window" in txt.lower() and "pressure" in txt.lower()}
    cell["ctx_run"] = runs

    # ---- 9. rescue epoch (opt-in --rescue-pct) --------------------------
    from ctx.rescue import RescueState
    rdir = tmp / "rescue"
    rdir.mkdir()
    rs = RescueState(rdir, RESCUE_PCT, workspace_id="ws_probe")
    # ~4 bytes/token: a transcript whose size matches the prompt size
    n_pairs = max(8, (size * 4) // 16_000)
    rr = random.Random(2024)
    msgs = [{"role": "user", "content": "task"}]
    for i in range(n_pairs):
        tid = f"toolu_{i:05d}"
        msgs.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": f"cat file{i}"}}]})
        body_txt = "".join(rr.choice("abcdefghijklmnop \n") for _ in range(16_000))
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "content": body_txt}]})
    body = json.dumps({"model": model, "messages": msgs}).encode()
    new_body, n_elided = rs.maybe_rescue(body, obs.last_window_pct)
    cell["rescue"] = {
        "rescue_pct": RESCUE_PCT,
        "window_pct_fed": obs.last_window_pct,
        "fired": n_elided > 0,
        "blocks_elided": n_elided,
        "request_bytes_before": len(body),
        "request_bytes_after": len(new_body),
        "tokens_removed_est": (len(body) - len(new_body)) // 4,
        "transcript_pairs": n_pairs,
    }
    Path(a.out).write_text(json.dumps(cell, indent=1, sort_keys=True))


if __name__ == "__main__":
    main()
