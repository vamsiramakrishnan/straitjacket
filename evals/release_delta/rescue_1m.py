#!/usr/bin/env python3
"""rescue_1m: Tier-1 lossless rescue over a long synthetic agent session, BASE vs HEAD.

What it measures
    How `--rescue-pct` rescue behaves over a 360-turn, ~900K-token session when the
    proxy's idea of the context window changes: BASE (v1.2.2) assumes 200K for
    nearly every model, HEAD (v1.3.0, catalog.context_window_for) knows that Opus
    4.6+/Sonnet 4.6+/Haiku 5.5/Fable/Mythos have 1M. Headline rows: window limit,
    request at which the first rescue epoch opens, epochs, blocks elided, bytes
    archived, prompt-cache prefix breaks, forced cache-write tokens and dollars,
    peak/mean prompt, whole-session cache read+write dollars, a 200K control model,
    a sonnet-5-5 + 1M beta header arm, and sensitivity at rescue-pct 25/50/85.

Real code driven, per tree (each arm in its own subprocess, PYTHONPATH=<arm src>)
    ctx.proxy._Observer.record()   -> window_pct from the previous response's usage
                                      and the tree's own context limit (window.json).
    ctx.rescue.RescueState.maybe_rescue(body, window_pct) -> the rewritten body.
    <head-src>/../evals/prefix_break.py (canon_messages, prefix_breaks,
    raw_roundtrip_break) over the rewritten request sequence, used for BOTH arms,
    epoch boundaries = requests on which RescueState._epochs advanced.
    <head-src> ctx.pricing (price_match, cost_usd_request) prices BOTH arms, in a
    helper subprocess with PYTHONPATH=<head-src>.
    Everything else (session, usage, cache accounting) is synthetic and a pure
    function of the fixed seed; the numbers are deterministic. Stubs embed the
    state-dir path, so the worker pads that path to a fixed length (51 chars) to be
    independent of the host temp dir; with a temp dir longer than ~18 chars the
    padding is impossible, a warning is printed and numbers shift slightly.
    Token counts are bytes/4 (ctx.textutil.estimate_tokens convention); no tokenizer
    is involved, so there is no tokenizer wobble.

How to run
    git worktree add ../sj-v1.2.2 v1.2.2
    git worktree add ../sj-v1.3.0 v1.3.0
    python evals/release_delta/rescue_1m.py \
        --base-src ../sj-v1.2.2/src --head-src ../sj-v1.3.0/src \
        --out-dir ./release-delta-out
    Writes <out-dir>/rescue_1m/{base,head}/cells/*.json (raw per-request rows and
    per-cell summaries) and <out-dir>/rescue_1m/summary.json. Takes a few minutes.
    --samples is accepted for CLI uniformity and ignored (deterministic probe).

Limits
    Synthetic session (tool mix, sizes, 12% failed edits are assumptions), simulated
    usage (cache_read = unchanged message prefix, cache_creation = the rest; no TTL,
    no partial hits), HEAD's break definition and price table applied to both arms,
    only cache read+write dollars (output and uncached input excluded). No default
    or recommended --rescue-pct exists: 70 is the value the repo's rescue tests use,
    and the sign of the whole-session cost delta depends on it (see the 25/50/85
    rows). Quality effects of eliding more or fewer blocks are not measured.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import platform
import random
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

NAME = "rescue_1m"

SEED = 20261205
TURNS = 360
TARGET_FINAL_TOKENS = 900_000  # raw (un-rescued) prompt tokens at the last request
SYSTEM_BYTES = 60_000          # constant system prompt = 15,000 tokens at 4 B/token
BYTES_PER_TOKEN = 4            # ctx.textutil.estimate_tokens convention
# A rescue stub embeds the absolute state-dir path (ctx.rescue._stub_prefix) when the
# state dir is not under the standard session layout, so stub size, prompt tokens and
# therefore epoch counts depend on that path's LENGTH. The earlier reported numbers were
# measured with a 51-char path (<tmp>/rescue1m-home-XXXXXXXX/rescue1m-state-XXXXXXXX
# under a 4-char tmp dir). The worker pads its state-dir name to this length so results
# do not depend on where the host's temp dir lives.
STATE_DIR_PATH_LEN = 51

# model id, extra beta flag (BASE honours the 1M beta header for sonnet-5* only)
MODELS = [
    ("claude-opus-5-5", False),
    ("claude-sonnet-5-5", False),
    ("claude-haiku-5-5", False),
    ("claude-sonnet-4-5", False),      # 200K control
    ("claude-sonnet-5-5", True),       # supplementary: 1M beta header sent
]
RESCUE_PCTS = [70.0, 25.0, 50.0, 85.0]
PRIMARY_PCT = 70.0
CELL_TIMEOUT_S = 1800
PRICE_TIMEOUT_S = 300


# ------------------------------------------------------------ session builder
_VOCAB_SEED = 7


def _vocab(rng: random.Random, n: int = 600) -> list[str]:
    syl = ["ar", "ba", "ce", "do", "el", "fi", "ga", "ho", "in", "jo", "ka", "lu",
           "mo", "ne", "or", "pa", "qu", "re", "si", "to", "un", "ve", "wo", "xi", "ya", "ze"]
    words = []
    for _ in range(n):
        words.append("".join(rng.choice(syl) for _ in range(rng.randint(1, 4))))
    return words


class _Text:
    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.words = _vocab(random.Random(_VOCAB_SEED))

    def lines(self, n_bytes: int, *, numbered: bool, tag: str) -> str:
        out: list[str] = []
        size = 0
        i = 1
        r = self.rng
        w = self.words
        while size < n_bytes:
            k = r.randint(3, 14)
            indent = " " * (4 * r.randint(0, 4))
            body = indent + " ".join(r.choice(w) for _ in range(k))
            if r.random() < 0.3:
                body += f"({r.choice(w)}, {r.choice(w)}) -> {r.choice(w)}"
            line = f"{i:>6}\t{body}" if numbered else body
            out.append(line)
            size += len(line) + 1
            i += 1
        s = "\n".join(out)
        return (f"# {tag}\n" + s)[:n_bytes]


def _lognorm(rng: random.Random, median: float, sigma: float, lo: int, hi: int) -> float:
    return max(lo, min(hi, math.exp(math.log(median) + sigma * rng.gauss(0, 1))))


def build_structure(seed: int, turns: int) -> list[dict]:
    """Per-turn structure (tool kinds, files, relative size draws). Pure function
    of (seed, turns). Sizes are rendered later under a global scale."""
    rng = random.Random(seed)
    n_files = 70
    files = [f"/work/repo/src/pkg{rng.randint(0, 9)}/mod_{i:02d}.py" for i in range(n_files)]
    file_size = {f: int(_lognorm(rng, 8000, 0.9, 700, 60000)) for f in files}
    read_once: list[str] = []
    out: list[dict] = []
    pending_retry: dict | None = None
    for t in range(turns):
        calls = []
        if pending_retry is not None:
            calls.append(pending_retry)
            pending_retry = None
        else:
            r = rng.random()
            n_calls = 2 if (rng.random() < 0.2 and r < 0.6) else 1
            for _ in range(n_calls):
                r = rng.random()
                if r < 0.35:
                    f = rng.choice(files)
                    read_once.append(f)
                    calls.append({"tool": "Read", "file": f,
                                  "bytes": int(file_size[f] * rng.uniform(0.85, 1.15))})
                elif r < 0.60:
                    calls.append({"tool": "Bash", "bytes": int(_lognorm(rng, 2600, 1.2, 120, 45000)),
                                  "cmd": rng.choice(["pytest -x -q", "ruff check .", "git diff --stat",
                                                     "python -m build", "make lint", "git log -n 20 --oneline"])})
                elif r < 0.75:
                    calls.append({"tool": "Grep", "bytes": int(_lognorm(rng, 1600, 0.8, 200, 12000)),
                                  "pat": rng.choice(["def ", "class ", "TODO", "import ", "raise "])})
                elif r < 0.80:
                    calls.append({"tool": "Glob", "bytes": int(_lognorm(rng, 900, 0.6, 150, 3500))})
                elif r < 0.95:
                    f = rng.choice(read_once or files)
                    fail = rng.random() < 0.12
                    call = {"tool": "Edit", "file": f, "old": int(rng.uniform(150, 2500)),
                            "new": int(rng.uniform(150, 3000)), "fail": fail}
                    calls.append(call)
                    if fail:
                        pending_retry = dict(call, fail=False)
                else:
                    f = rng.choice(files)
                    calls.append({"tool": "Write", "file": f, "content": int(_lognorm(rng, 4500, 0.8, 800, 12000))})
        out.append({"calls": calls, "think": int(_lognorm(rng, 450, 0.7, 100, 1800))})
    return out


def render_session(structure: list[dict], scale: float, seed: int) -> list[dict]:
    """Messages list for the full session. messages[0] = task; then per turn an
    assistant message (text + tool_use blocks) and a user message (tool_results)."""
    tx = _Text(seed + 1)
    msgs: list[dict] = [{"role": "user", "content": [{"type": "text", "text": tx.lines(1800, numbered=False, tag="task")}]}]
    nid = 0
    for t, turn in enumerate(structure):
        asst: list[dict] = [{"type": "text", "text": tx.lines(max(60, int(turn["think"] * 1.0)), numbered=False, tag=f"turn {t}")}]
        results: list[dict] = []
        for c in turn["calls"]:
            nid += 1
            tid = f"toolu_{nid:06d}"
            tool = c["tool"]
            if tool == "Read":
                inp = {"file_path": c["file"]}
                res = tx.lines(max(300, int(c["bytes"] * scale)), numbered=True, tag=c["file"])
                err = False
            elif tool == "Bash":
                inp = {"command": c["cmd"], "description": f"run {c['cmd']}"}
                res = tx.lines(max(100, int(c["bytes"] * scale)), numbered=False, tag=c["cmd"])
                err = False
            elif tool == "Grep":
                inp = {"pattern": c["pat"], "path": "/work/repo/src", "output_mode": "content"}
                res = tx.lines(max(150, int(c["bytes"] * scale)), numbered=False, tag="grep " + c["pat"])
                err = False
            elif tool == "Glob":
                inp = {"pattern": "**/*.py"}
                res = tx.lines(max(120, int(c["bytes"] * scale)), numbered=False, tag="glob")
                err = False
            elif tool == "Edit":
                inp = {"file_path": c["file"],
                       "old_string": tx.lines(max(60, int(c["old"] * scale)), numbered=False, tag="old"),
                       "new_string": tx.lines(max(60, int(c["new"] * scale)), numbered=False, tag="new")}
                if c["fail"]:
                    res = "<tool_use_error>String to replace not found in file.</tool_use_error>"
                    err = True
                else:
                    res = f"The file {c['file']} has been updated successfully."
                    err = False
            else:  # Write
                inp = {"file_path": c["file"], "content": tx.lines(max(300, int(c["content"] * scale)), numbered=False, tag="write")}
                res = f"File created successfully at: {c['file']}"
                err = False
            asst.append({"type": "tool_use", "id": tid, "name": tool, "input": inp})
            tr: dict = {"type": "tool_result", "tool_use_id": tid, "content": res}
            if err:
                tr["is_error"] = True
            results.append(tr)
        msgs.append({"role": "assistant", "content": asst})
        msgs.append({"role": "user", "content": results})
    return msgs


def request_body(model: str, system: str, msgs: list[dict]) -> bytes:
    # compact JSON, as the real client sends it
    return json.dumps({"model": model, "max_tokens": 8192, "system": system, "messages": msgs},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _msg_bytes(m: dict) -> int:
    return len(json.dumps(m, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def calibrate(structure: list[dict]) -> tuple[float, list[dict]]:
    """Find the size scale so that the full raw prompt is TARGET_FINAL_TOKENS.
    Deterministic fixed-point iteration on the scale."""
    scale = 1.0
    for _ in range(6):
        msgs = render_session(structure, scale, SEED)
        raw = (SYSTEM_BYTES + sum(_msg_bytes(m) for m in msgs)) // BYTES_PER_TOKEN
        if abs(raw - TARGET_FINAL_TOKENS) / TARGET_FINAL_TOKENS < 0.005:
            break
        # only the result-text part scales; fixed overhead is ~constant
        scale *= TARGET_FINAL_TOKENS / raw
    return scale, msgs


# ------------------------------------------------------------------- worker
def _load_prefix_break(path: str):
    spec = importlib.util.spec_from_file_location("prefix_break_head", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_state_dir(base: str | None) -> Path:
    """Fresh state dir whose absolute path is exactly STATE_DIR_PATH_LEN chars when the
    base dir is short enough (otherwise the shortest possible; the length is recorded)."""
    base = base or tempfile.gettempdir()
    plen = STATE_DIR_PATH_LEN - len(base) - 1 - 8      # mkdtemp adds 8 random chars
    if plen < 1:
        return Path(tempfile.mkdtemp(prefix="r-", dir=base))
    return Path(tempfile.mkdtemp(prefix=("rescue1m-state-" + "x" * plen)[:plen], dir=base))


def worker(model: str, beta: bool, pct: float, out_path: str, prefix_break_path: str) -> None:
    """One (model, beta, pct) cell, run inside an arm subprocess (ctx from that arm)."""
    import ctx
    from ctx.proxy import _Observer
    from ctx.rescue import RescueState

    pb = _load_prefix_break(prefix_break_path)
    structure = build_structure(SEED, TURNS)
    scale, msgs = calibrate(structure)
    system = _Text(SEED + 2).lines(SYSTEM_BYTES, numbered=False, tag="system")
    msg_bytes = [_msg_bytes(m) for m in msgs]

    state_dir = _make_state_dir(os.environ.get("TMPDIR", None))
    try:
        obs = _Observer(state_dir, "ws")
        rs = RescueState(state_dir, pct, workspace_id="ws")

        rows: list[dict] = []
        prev_canon: list[bytes] | None = None
        prev_body: bytes | None = None
        first_rewritten_roundtrip_break = None
        context_limit_seen = None
        t0 = time.time()
        undeclared: list[dict] = []
        declared_listed = 0
        for k in range(1, TURNS + 1):
            n_msgs = 1 + 2 * k
            sub = msgs[:n_msgs]
            raw_bytes_msgs = sum(msg_bytes[:n_msgs])
            raw_tokens = (SYSTEM_BYTES + raw_bytes_msgs) // BYTES_PER_TOKEN
            body = request_body(model, system, sub)
            win_in = obs.last_window_pct
            ep0 = rs._epochs
            new_body, n_elided = rs.maybe_rescue(body, win_in)
            ep1 = rs._epochs
            epoch_opened = ep1 > ep0
            if first_rewritten_roundtrip_break is None and new_body != body:
                first_rewritten_roundtrip_break = bool(pb.raw_roundtrip_break(body))
            cur_canon = pb.canon_messages(new_body)
            cur_msg_bytes = [len(c) for c in cur_canon]
            total_bytes = SYSTEM_BYTES + sum(cur_msg_bytes)
            prompt_tokens = total_bytes // BYTES_PER_TOKEN
            # first message index where this request diverges from the previous one
            if prev_canon is None:
                diverge = 0
                prev_len = 0
            else:
                prev_len = len(prev_canon)
                diverge = prev_len
                for j in range(min(prev_len, len(cur_canon))):
                    if cur_canon[j] != prev_canon[j]:
                        diverge = j
                        break
            broke = prev_canon is not None and diverge < prev_len
            # cache accounting: everything before `diverge` (plus the constant system
            # prefix) is a cache read; everything from `diverge` on is written.
            written_bytes = sum(cur_msg_bytes[diverge:])
            written_tokens = written_bytes // BYTES_PER_TOKEN
            if prev_canon is None:
                written_tokens = prompt_tokens  # first request writes the system prefix too
            read_tokens = prompt_tokens - written_tokens
            organic_bytes = sum(cur_msg_bytes[prev_len:]) if prev_canon is not None else 0
            organic_tokens = organic_bytes // BYTES_PER_TOKEN if prev_canon is not None else prompt_tokens
            forced_tokens = max(0, written_tokens - organic_tokens) if broke else 0
            # real function: pairwise prefix_breaks (identical result to the full-list
            # call because the function compares each request with its predecessor)
            if prev_body is not None:
                res = pb.prefix_breaks([prev_body, new_body], {1} if epoch_opened else set())
                for e in res:
                    if e.get("declared"):
                        declared_listed += 1
                    else:
                        undeclared.append({"request": k, **{kk: vv for kk, vv in e.items() if kk != "request"}})
            usage = {"input_tokens": 0, "cache_read_input_tokens": read_tokens,
                     "cache_creation_input_tokens": written_tokens, "output_tokens": 400}
            obs.record(path="/v1/messages", status=200,
                       req_obs={"model": model, "prefix": {}, "req_bytes": len(new_body), "messages": len(cur_canon)},
                       usage=usage, beta_1m_header=beta)
            if context_limit_seen is None:
                try:
                    context_limit_seen = json.loads((state_dir / "window.json").read_text())
                except Exception:
                    context_limit_seen = None
            rows.append({
                "k": k, "raw_tokens": raw_tokens, "prompt_tokens": prompt_tokens,
                "window_pct_in": win_in, "epoch_opened": epoch_opened, "epochs": ep1,
                "blocks_elided_this_req": n_elided, "broke": broke, "diverge_msg": diverge,
                "written_tokens": written_tokens, "organic_tokens": organic_tokens,
                "forced_tokens": forced_tokens, "read_tokens": read_tokens,
            })
            prev_canon = cur_canon
            prev_body = new_body
            del body, sub

        elided_dir = state_dir / "elided"
        blobs = [p for p in elided_dir.glob("*") if p.is_file() and not p.name.startswith(".")] if elided_dir.exists() else []
        result = {
            "ctx_file": ctx.__file__, "state_dir_path_len": len(str(state_dir)),
            "model": model, "beta_1m_header": beta, "rescue_pct": pct,
            "scale": scale, "turns": TURNS,
            "context_limit_in_window_json": (context_limit_seen or {}).get("context_limit"),
            "window_known": (context_limit_seen or {}).get("window_known", "n/a (field absent in this tree)"),
            "elided_blob_count": len(blobs),
            "elided_blob_bytes": sum(p.stat().st_size for p in blobs),
            "rs_elided_tool_results": len(rs._elide), "rs_elided_tool_uses": len(rs._elide_tool_use),
            "final_epochs": rs._epochs,
            "degraded_reason": getattr(rs, "degraded_reason", "n/a (attribute absent in this tree)"),
            "raw_roundtrip_break_first_rewritten": first_rewritten_roundtrip_break,
            "undeclared_breaks": undeclared, "declared_listed": declared_listed,
            "wall_s": round(time.time() - t0, 1),
            "rows": rows,
        }
        Path(out_path).write_text(json.dumps(result))
    finally:
        shutil.rmtree(state_dir, ignore_errors=True)


# ---------------------------------------------------------------- aggregation
_PRICE_CODE = r"""
import json, sys
import ctx, ctx.pricing as p
d = json.load(sys.stdin)
price, matched = p.price_match(d["model"])
tot = forced = forced_base = 0.0
for r in d["rows"]:
    tot += price.cost_usd_request(cache_read_tokens=r["read"], cache_write_tokens=r["write"])
    if r["forced"]:
        prompt = r["read"] + r["write"]   # card selection by the request's whole prompt
        lc = price.long_context
        w = lc.cache_write if (lc is not None and prompt > lc.above_prompt_tokens) else price.cache_write
        forced += r["forced"] * w / 1e6
        forced_base += r["forced"] * price.cache_write / 1e6
print(json.dumps({"matched": matched, "row": price.match, "cache_write_per_mtok": price.cache_write,
                  "cache_read_per_mtok": price.cache_read,
                  "long_context": None if price.long_context is None else {
                      "above_prompt_tokens": price.long_context.above_prompt_tokens,
                      "cache_write": price.long_context.cache_write,
                      "cache_read": price.long_context.cache_read},
                  "ctx_file": ctx.__file__,
                  "total_cache_usd": tot, "forced_write_usd": forced, "forced_write_usd_base_rate": forced_base}))
"""


def _under(path: str, root: str) -> bool:
    p = os.path.realpath(path)
    r = os.path.realpath(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def _arm_env(src: str, home: str) -> dict:
    return {
        "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", ""),
        "PYTHONPATH": src, "PYTHONDONTWRITEBYTECODE": "1",
        "CTX_SEARCH_ENGINE": "python", "CTX_MAP_ENGINE": "builtin", "CTX_CODE_ENGINE": "ast",
        "CTX_STATE_HOME": home, "HOME": home, "TMPDIR": home,
        "XDG_STATE_HOME": home, "XDG_DATA_HOME": home, "XDG_CACHE_HOME": home,
    }


def _price_helper(price_src: str, home: str, model: str, rows: list[dict]) -> dict:
    """Dollar conversion with HEAD's ctx.pricing (same table for both arms)."""
    env = _arm_env(price_src, home)
    payload = {"model": model, "rows": [{"read": r["read_tokens"], "write": r["written_tokens"],
                                         "forced": r["forced_tokens"]} for r in rows]}
    p = subprocess.run([sys.executable, "-c", _PRICE_CODE], input=json.dumps(payload),
                       capture_output=True, text=True, env=env, check=True, timeout=PRICE_TIMEOUT_S)
    out = json.loads(p.stdout)
    if not _under(out["ctx_file"], price_src):
        raise RuntimeError(f"price helper imported ctx from {out['ctx_file']!r}, not under {price_src!r}")
    return out


def summarize(res: dict, price_src: str, home: str) -> dict:
    rows = res["rows"]
    first = next((r for r in rows if r["epoch_opened"]), None)
    forced = sum(r["forced_tokens"] for r in rows)
    written = sum(r["written_tokens"] for r in rows)
    organic = sum(r["organic_tokens"] for r in rows)
    reads = sum(r["read_tokens"] for r in rows)
    breaks = [r for r in rows if r["broke"]]
    declared_epochs = [r for r in rows if r["epoch_opened"]]
    price = _price_helper(price_src, home, res["model"], rows)
    # reference: the same session with NO rescue at all (prompt = raw transcript,
    # one cache read of the previous prompt plus the organic new tail per request)
    ref_rows = []
    prev_raw = 0
    for r in rows:
        w = r["raw_tokens"] - prev_raw
        ref_rows.append({"read_tokens": prev_raw, "written_tokens": w, "forced_tokens": 0})
        prev_raw = r["raw_tokens"]
    ref_price = _price_helper(price_src, home, res["model"], ref_rows)
    final = rows[-1]
    peak = max(r["prompt_tokens"] for r in rows)
    real_window = 200_000 if res["model"] == "claude-sonnet-4-5" else 1_000_000
    return {
        "model": res["model"], "beta_1m_header": res["beta_1m_header"], "rescue_pct": res["rescue_pct"],
        "ctx_file": res["ctx_file"], "state_dir_path_len": res["state_dir_path_len"],
        "context_limit_used_by_proxy": res["context_limit_in_window_json"],
        "window_known": res["window_known"],
        "first_epoch_request": None if first is None else first["k"],
        "first_epoch_trigger_window_pct": None if first is None else first["window_pct_in"],
        "first_epoch_raw_prompt_tokens": None if first is None else first["raw_tokens"],
        "first_epoch_rewritten_prompt_tokens": None if first is None else first["prompt_tokens"],
        "epochs": res["final_epochs"],
        "tool_results_elided": res["rs_elided_tool_results"], "tool_uses_elided": res["rs_elided_tool_uses"],
        "blocks_elided": res["rs_elided_tool_results"] + res["rs_elided_tool_uses"],
        "bytes_elided_archived": res["elided_blob_bytes"], "archived_blob_files": res["elided_blob_count"],
        "prefix_break_requests": len(breaks),
        "declared_epoch_boundaries": len(declared_epochs),
        "undeclared_breaks": len(res["undeclared_breaks"]),
        "undeclared_break_detail": res["undeclared_breaks"][:5],
        "breaks_without_declared_epoch": sum(1 for r in breaks if not r["epoch_opened"]),
        "declared_without_actual_break": sum(1 for r in declared_epochs if not r["broke"]),
        "forced_cache_write_tokens": forced,
        "forced_cache_write_usd": price["forced_write_usd"],
        "forced_cache_write_usd_base_rate": price["forced_write_usd_base_rate"],
        "total_cache_write_tokens": written, "organic_cache_write_tokens": organic,
        "total_cache_read_tokens": reads,
        "total_cache_usd_read_plus_write": price["total_cache_usd"],
        "no_rescue_reference_cache_usd_read_plus_write": ref_price["total_cache_usd"],
        "no_rescue_reference_cache_read_tokens": sum(r["read_tokens"] for r in ref_rows),
        "no_rescue_reference_cache_write_tokens": sum(r["written_tokens"] for r in ref_rows),
        "peak_prompt_tokens": peak,
        "final_prompt_tokens": final["prompt_tokens"], "final_raw_prompt_tokens": final["raw_tokens"],
        "mean_prompt_tokens": sum(r["prompt_tokens"] for r in rows) // len(rows),
        "requests_over_true_window": sum(1 for r in rows if r["prompt_tokens"] > real_window),
        "requests_raw_over_true_window": sum(1 for r in rows if r["raw_tokens"] > real_window),
        "true_window": real_window,
        "median_diverge_msg_at_breaks": (sorted(r["diverge_msg"] for r in breaks)[len(breaks) // 2] if breaks else None),
        "mean_forced_tokens_per_break": (forced // len(breaks)) if breaks else 0,
        "raw_roundtrip_break_first_rewritten": res["raw_roundtrip_break_first_rewritten"],
        "degraded_reason": res["degraded_reason"],
        "price_row": price["row"], "price_matched": price["matched"],
        "price_cache_write_per_mtok": price["cache_write_per_mtok"],
        "price_cache_read_per_mtok": price["cache_read_per_mtok"],
        "price_long_context": price["long_context"], "price_ctx_file": price["ctx_file"],
        "worker_wall_s": res["wall_s"],
        "epoch_requests": [r["k"] for r in declared_epochs],
        "prompt_tokens_every_30": [[r["k"], r["prompt_tokens"], r["raw_tokens"]] for r in rows if r["k"] % 30 == 0],
    }


def run_arm(arm: str, src: str, price_src: str, prefix_break_path: str, arm_dir: Path,
            workers: int, pcts: list[float]) -> list[dict]:
    """All cells of one arm. Each cell = fresh worker subprocess, fresh state/HOME."""
    cells_dir = arm_dir / "cells"
    cells_dir.mkdir(parents=True, exist_ok=True)
    homes: list[str] = []
    cells = [(m, b, p) for (m, b) in MODELS for p in pcts]
    try:
        def one(cell):
            m, b, p = cell
            home = tempfile.mkdtemp(prefix="rescue1m-home-")   # fresh HOME/TMPDIR/CTX_STATE_HOME per cell
            homes.append(home)
            tag = f"{m}-{int(b)}-{p:g}"
            raw_path = cells_dir / f"{tag}.raw.json"
            cmd = [sys.executable, os.path.abspath(__file__), "--worker", "--model", m, "--pct", str(p),
                   "--wout", str(raw_path), "--prefix-break", prefix_break_path] + (["--beta"] if b else [])
            pr = subprocess.run(cmd, env=_arm_env(src, home), capture_output=True, text=True,
                                timeout=CELL_TIMEOUT_S)
            if pr.returncode != 0:
                raise RuntimeError(f"{arm} worker {cell} failed: {pr.stderr[-2000:]}")
            res = json.loads(raw_path.read_text())
            if not _under(res["ctx_file"], src):
                raise RuntimeError(f"{arm} worker imported ctx from {res['ctx_file']!r}, not under {src!r}")
            s = summarize(res, price_src, home)
            (cells_dir / f"{tag}.summary.json").write_text(json.dumps(s, indent=1))
            return s

        with ThreadPoolExecutor(max_workers=workers) as ex:
            return list(ex.map(one, cells))
    finally:
        for h in homes:
            shutil.rmtree(h, ignore_errors=True)


# ----------------------------------------------------------------------- rows
def _fmt_change(b, h) -> str:
    def num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    if not (num(b) and num(h)):
        return "n/a" if b == h else "differs"
    d = h - b
    if isinstance(b, float) or isinstance(h, float):
        ds = f"{d:+,.4f}"
    else:
        ds = f"{d:+,}"
    if b:
        return f"{ds} ({d / b * 100:+.1f}%, {h / b:.2f}x)"
    return ds


def _row(name: str, unit: str, b, h) -> dict:
    return {"name": name, "unit": unit, "base": b, "head": h, "change": _fmt_change(b, h)}


def build_rows(base: list[dict], head: list[dict]) -> list[dict]:
    def idx(cells):
        return {(c["model"], bool(c["beta_1m_header"]), float(c["rescue_pct"])): c for c in cells}
    B, H = idx(base), idx(head)
    pcts = sorted({k[2] for k in B})
    rows: list[dict] = []

    def both(model, beta, pct, key):
        return B[(model, beta, pct)][key], H[(model, beta, pct)][key]

    def add(name, unit, model, beta, pct, key, scale=None):
        if (model, beta, pct) not in B:
            return
        b, h = both(model, beta, pct, key)
        if scale is not None and b is not None:
            b, h = round(b, scale), round(h, scale)
        rows.append(_row(name, unit, b, h))

    P = PRIMARY_PCT
    tag = f"[{P:g}]"
    opus, sonnet, haiku, ctrl = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-sonnet-4-5"
    if P in pcts:
        for m in (opus, sonnet, haiku, ctrl):
            add(f"Proxy window limit, {m} (window.json context_limit)", "tokens", m, False, P,
                "context_limit_used_by_proxy")
        add(f"Proxy window limit, {sonnet} + 1M beta header", "tokens", sonnet, True, P,
            "context_limit_used_by_proxy")
        add(f"window_known flag in window.json, {opus}", "bool/absent", opus, False, P, "window_known")
        add(f"First rescue epoch opens at request {tag}", "request #", opus, False, P, "first_epoch_request")
        add(f"Window pct handed to maybe_rescue at the first epoch {tag}", "percent", opus, False, P,
            "first_epoch_trigger_window_pct")
        add(f"Raw (un-rescued) prompt size at the request that opens the first epoch {tag}", "tokens",
            opus, False, P, "first_epoch_raw_prompt_tokens")
        add(f"Rewritten prompt size right after the first epoch {tag}", "tokens", opus, False, P,
            "first_epoch_rewritten_prompt_tokens")
        add(f"Rescue epochs opened over {TURNS} turns {tag}", "count", opus, False, P, "epochs")
        add(f"Tool blocks elided by end of session (tool_result + edit tool_use) {tag}", "blocks",
            opus, False, P, "blocks_elided")
        add(f"  of which tool_results {tag}", "blocks", opus, False, P, "tool_results_elided")
        add(f"  of which tool_uses {tag}", "blocks", opus, False, P, "tool_uses_elided")
        add(f"Bytes archived to the elided/ directory {tag}", "bytes", opus, False, P, "bytes_elided_archived")
        add(f"Archived blob files {tag}", "files", opus, False, P, "archived_blob_files")
        add(f"Prompt-cache prefix-break requests (prefix_break.py) {tag}", "count", opus, False, P,
            "prefix_break_requests")
        add(f"Undeclared breaks (mutated/shrunk, no epoch boundary) {tag}", "count", opus, False, P,
            "undeclared_breaks")
        add(f"Breaks with no declared epoch {tag}", "count", opus, False, P, "breaks_without_declared_epoch")
        add(f"Declared epochs with no actual break {tag}", "count", opus, False, P, "declared_without_actual_break")
        add(f"Median first-diverging message index at breaks {tag}", "message index", opus, False, P,
            "median_diverge_msg_at_breaks")
        add(f"Mean forced cache-write tokens per break {tag}", "tokens", opus, False, P,
            "mean_forced_tokens_per_break")
        add(f"Forced cache-write tokens from breaks {tag}", "tokens", opus, False, P, "forced_cache_write_tokens")
        add(f"Forced cache-write cost, {opus} (HEAD price table) {tag}", "USD", opus, False, P,
            "forced_cache_write_usd", 4)
        add(f"Forced cache-write cost, {sonnet} {tag}", "USD", sonnet, False, P, "forced_cache_write_usd", 4)
        add(f"Forced cache-write cost, {haiku} (per-request long-context card) {tag}", "USD", haiku, False, P,
            "forced_cache_write_usd", 4)
        add(f"Forced cache-write cost, {haiku} at base write rate {tag}", "USD", haiku, False, P,
            "forced_cache_write_usd_base_rate", 4)
        add(f"Whole-session cache read+write cost, {opus} {tag}", "USD", opus, False, P,
            "total_cache_usd_read_plus_write", 4)
        add(f"Whole-session cache read+write cost, {sonnet} {tag}", "USD", sonnet, False, P,
            "total_cache_usd_read_plus_write", 4)
        add(f"Whole-session cache read+write cost, {haiku} (long-context card) {tag}", "USD", haiku, False, P,
            "total_cache_usd_read_plus_write", 4)
        add(f"No-rescue reference cache read+write cost, {opus} {tag}", "USD", opus, False, P,
            "no_rescue_reference_cache_usd_read_plus_write", 4)
        add(f"No-rescue reference cache read+write cost, {sonnet} {tag}", "USD", sonnet, False, P,
            "no_rescue_reference_cache_usd_read_plus_write", 4)
        add(f"No-rescue reference cache read+write cost, {haiku} {tag}", "USD", haiku, False, P,
            "no_rescue_reference_cache_usd_read_plus_write", 4)
        add(f"Total cache-read tokens {tag}", "tokens", opus, False, P, "total_cache_read_tokens")
        add(f"Total cache-write tokens {tag}", "tokens", opus, False, P, "total_cache_write_tokens")
        add(f"Peak prompt size sent to the model {tag}", "tokens", opus, False, P, "peak_prompt_tokens")
        add(f"Mean prompt size sent to the model {tag}", "tokens", opus, False, P, "mean_prompt_tokens")
        add(f"Final-request prompt size (raw is {B[(opus, False, P)]['final_raw_prompt_tokens']:,}) {tag}",
            "tokens", opus, False, P, "final_prompt_tokens")

        # structural metrics must be identical across the three 1M-capable models per arm
        def structural(c):
            return (c["first_epoch_request"], c["epochs"], c["blocks_elided"], c["bytes_elided_archived"],
                    c["prefix_break_requests"], c["forced_cache_write_tokens"], c["peak_prompt_tokens"])
        disagree_b = sum(1 for m in (sonnet, haiku) if structural(B[(m, False, P)]) != structural(B[(opus, False, P)]))
        disagree_h = sum(1 for m in (sonnet, haiku) if structural(H[(m, False, P)]) != structural(H[(opus, False, P)]))
        rows.append(_row(f"Models (sonnet-5-5, haiku-5-5) whose structural metrics differ from opus-5-5 {tag}",
                         "count", disagree_b, disagree_h))

        # 200K control and the 1M-beta-header arm
        for key, label, unit, sc in (("first_epoch_request", "first epoch request", "request #", None),
                                     ("epochs", "epochs", "count", None),
                                     ("blocks_elided", "blocks elided", "blocks", None),
                                     ("prefix_break_requests", "prefix-break requests", "count", None),
                                     ("forced_cache_write_tokens", "forced cache-write tokens", "tokens", None),
                                     ("forced_cache_write_usd", "forced cache-write cost", "USD", 4),
                                     ("total_cache_usd_read_plus_write", "whole-session cache read+write cost", "USD", 4),
                                     ("peak_prompt_tokens", "peak prompt tokens", "tokens", None)):
            add(f"{ctrl} control (200K): {label} {tag}", unit, ctrl, False, P, key, sc)
        for key, label, unit, sc in (("first_epoch_request", "first epoch request", "request #", None),
                                     ("epochs", "epochs", "count", None),
                                     ("blocks_elided", "blocks elided", "blocks", None),
                                     ("forced_cache_write_tokens", "forced cache-write tokens", "tokens", None),
                                     ("forced_cache_write_usd", "forced cache-write cost", "USD", 4),
                                     ("total_cache_usd_read_plus_write", "whole-session cache read+write cost", "USD", 4)):
            add(f"{sonnet} + 1M beta header (supplementary): {label} {tag}", unit, sonnet, True, P, key, sc)

    # sensitivity at the other rescue percentages (sonnet-5-5 dollars, 1M models' counts)
    for p in pcts:
        if p == P:
            continue
        t = f"[{p:g}]"
        add(f"Sensitivity: first rescue epoch request, {sonnet} {t}", "request #", sonnet, False, p,
            "first_epoch_request")
        add(f"Sensitivity: rescue epochs, {sonnet} {t}", "count", sonnet, False, p, "epochs")
        add(f"Sensitivity: blocks elided, {sonnet} {t}", "blocks", sonnet, False, p, "blocks_elided")
        add(f"Sensitivity: forced cache-write tokens, {sonnet} {t}", "tokens", sonnet, False, p,
            "forced_cache_write_tokens")
        add(f"Sensitivity: forced cache-write cost, {sonnet} {t}", "USD", sonnet, False, p,
            "forced_cache_write_usd", 4)
        add(f"Sensitivity: whole-session cache read+write cost, {sonnet} {t}", "USD", sonnet, False, p,
            "total_cache_usd_read_plus_write", 4)
    return rows


# ------------------------------------------------------------------ main / env
def _run_tool(name: str, args: list[str]) -> str:
    exe = shutil.which(name)
    if not exe:
        return "unavailable"
    try:
        p = subprocess.run([exe] + args, capture_output=True, text=True, timeout=20)
        return (p.stdout or p.stderr).strip() or "unavailable"
    except Exception as e:  # pragma: no cover
        return f"unavailable ({type(e).__name__})"


def _load() -> list[float]:
    try:
        return [round(x, 2) for x in os.getloadavg()]
    except OSError:  # pragma: no cover
        return []


def _environment(load_before: list[float]) -> dict:
    tmp = tempfile.gettempdir()
    return {
        "python": sys.version.split()[0], "python_implementation": platform.python_implementation(),
        "git": _run_tool("git", ["--version"]), "cpu_count": os.cpu_count(),
        "platform": platform.platform(),
        "tmp_fs_type": _run_tool("stat", ["-f", "-c", "%T", tmp]),
        "load_avg_before": load_before, "load_avg_after": _load(),
    }


def _print_table(rows: list[dict]) -> None:
    def s(v):
        if isinstance(v, float):
            return f"{v:,.4f}"
        if isinstance(v, int) and not isinstance(v, bool):
            return f"{v:,}"
        return str(v)
    wn = max(len(r["name"]) for r in rows)
    wb = max(len(s(r["base"])) for r in rows + [{"base": "base"}])
    wh = max(len(s(r["head"])) for r in rows + [{"head": "head"}])
    print(f"{'name':<{wn}}  {'unit':<14} {'base':>{wb}}  {'head':>{wh}}  change")
    for r in rows:
        print(f"{r['name']:<{wn}}  {r['unit']:<14} {s(r['base']):>{wb}}  {s(r['head']):>{wh}}  {r['change']}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Rescue behaviour over a long 1M-window session, BASE vs HEAD "
                                             "(deterministic; see the module docstring).")
    ap.add_argument("--base-src", help="BASE tree's src directory (contains the ctx package)")
    ap.add_argument("--head-src", help="HEAD tree's src directory (contains ctx; its ../evals/prefix_break.py is used)")
    ap.add_argument("--out-dir", help="output directory; raw data goes to <out-dir>/rescue_1m/")
    ap.add_argument("--samples", type=int, default=None, help="accepted for CLI uniformity; ignored (deterministic)")
    ap.add_argument("--workers", type=int, default=3, help="parallel cells per arm (arms run one after the other)")
    ap.add_argument("--pcts", default=",".join(f"{p:g}" for p in RESCUE_PCTS),
                    help="comma-separated rescue percentages (default %(default)s; 70 is the primary)")
    # internal worker mode
    ap.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--model", help=argparse.SUPPRESS)
    ap.add_argument("--beta", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--pct", type=float, help=argparse.SUPPRESS)
    ap.add_argument("--wout", help=argparse.SUPPRESS)
    ap.add_argument("--prefix-break", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.worker:
        worker(a.model, a.beta, a.pct, a.wout, a.prefix_break)
        return
    if not (a.base_src and a.head_src and a.out_dir):
        ap.error("--base-src, --head-src and --out-dir are required")

    load_before = _load()
    base_src = os.path.abspath(a.base_src)
    head_src = os.path.abspath(a.head_src)
    for label, p in (("base", base_src), ("head", head_src)):
        if not os.path.isfile(os.path.join(p, "ctx", "__init__.py")):
            ap.error(f"--{label}-src {p!r} has no ctx/__init__.py")
    prefix_break = os.path.abspath(os.path.join(head_src, os.pardir, "evals", "prefix_break.py"))
    if not os.path.isfile(prefix_break):
        ap.error("HEAD tree has no evals/prefix_break.py (expected next to its src directory)")
    pcts = [float(x) for x in a.pcts.split(",") if x.strip()]
    if PRIMARY_PCT not in pcts:
        print(f"note: primary rescue-pct {PRIMARY_PCT:g} not in --pcts; only sensitivity rows will be produced",
              file=sys.stderr)
    out = Path(os.path.abspath(a.out_dir)) / NAME
    out.mkdir(parents=True, exist_ok=True)
    workers = max(1, min(a.workers, 8))

    t0 = time.time()
    cells = {}
    for arm, src in (("base", base_src), ("head", head_src)):
        cells[arm] = run_arm(arm, src, head_src, prefix_break, out / arm, workers, pcts)
        print(f"[{arm}] {len(cells[arm])} cells done in {time.time() - t0:.0f}s", file=sys.stderr)

    ctx_files = {}
    for arm, src in (("base", base_src), ("head", head_src)):
        files = sorted({c["ctx_file"] for c in cells[arm]})
        if len(files) != 1 or not _under(files[0], src):
            raise SystemExit(f"{arm}: ctx.__file__ {files} not under {src}")
        ctx_files[arm] = files[0]
    price_files = sorted({c["price_ctx_file"] for arm in cells for c in cells[arm]})
    if any(not _under(f, head_src) for f in price_files):
        raise SystemExit(f"price helper ctx files {price_files} not under {head_src}")

    lens = {c["state_dir_path_len"] for arm in cells for c in cells[arm]}
    if lens != {STATE_DIR_PATH_LEN}:
        print(f"warning: state-dir path length(s) {sorted(lens)} != {STATE_DIR_PATH_LEN}; stub sizes, and so "
              "epoch/token numbers, will differ slightly from the reference run (use a shorter temp dir)",
              file=sys.stderr)
    rows = build_rows(cells["base"], cells["head"])
    summary = {
        "probe": NAME, "rows": rows, "ctx_files": ctx_files, "price_ctx_files": price_files,
        "environment": _environment(load_before),
        "inputs": {"seed": SEED, "turns": TURNS, "target_final_raw_prompt_tokens": TARGET_FINAL_TOKENS,
                   "system_bytes": SYSTEM_BYTES, "bytes_per_token": BYTES_PER_TOKEN,
                   "models": [{"model": m, "beta_1m_header": b} for m, b in MODELS],
                   "rescue_pcts": pcts, "primary_pct": PRIMARY_PCT,
                   "state_dir_path_len": sorted({c["state_dir_path_len"] for arm in cells for c in cells[arm]}),
                   "state_dir_path_len_reference": STATE_DIR_PATH_LEN,
                   "defaults": {"keep_recent": 6, "min_block_bytes": 1024, "superseded_min_bytes": 512},
                   "samples": "n/a (deterministic)", "runtime_s": round(time.time() - t0, 1)},
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    _print_table(rows)
    print(f"\nctx_files: {ctx_files}\nsummary: {out / 'summary.json'}")


if __name__ == "__main__":
    main()
