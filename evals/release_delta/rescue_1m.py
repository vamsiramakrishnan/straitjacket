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

    Every cell is also priced under a second cache accounting, the 20-position
    lookback (CACHE_LOOKBACK): a request reads the newest still-valid cache entry
    within 20 positions of its own end, so a change deeper than that rewrites the
    whole conversation, where the per-message accounting above rewrites only the
    messages from the change on. A second table (HEAD only, BREAK_EVEN_CELLS) runs
    the opt-in break-even trigger (RescueState(break_even=True), `--rescue-break-even`)
    and compares it with HEAD's threshold cells and with no rescue, with and
    without idle gaps (IDLE_S every IDLE_EVERY requests, past the 5-minute cache
    lifetime, on a synthetic clock). Each cell also records maybe_rescue's wall
    time per request (timing rows: indicative, cells run in parallel). Pass
    --no-break-even for a HEAD tree without the break-even trigger; a break-even
    cell on such a tree fails loudly.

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
    function of the fixed seed; the numbers are deterministic. Each cell's rescue
    state dir is in the real `ctx wrap` layout, <temp workspace>/<LEDGER_DIR_NAME>/proxy
    (LEDGER_DIR_NAME imported from ctx.sessiondir inside the worker), so rescue's
    _stub_prefix yields the constant workspace-relative prefix
    '<LEDGER_DIR_NAME>/proxy' and the results do not depend on the temp path. The
    worker fails if _stub_prefix returns anything else, or if the temp path has a
    'ledgers' component (rescue then treats the dir as a private ledger and words
    stubs differently). workspace_id is "ws" (not
    "ws_...": no workspace store), i.e. stubs are file-backed addresses.
    Token counts are bytes/4 (ctx.textutil.estimate_tokens convention); no tokenizer
    is involved, so there is no tokenizer wobble.

How to run
    From the repo root:
        git fetch --tags origin
        git worktree add ../sj-v1.2.2 v1.2.2
        git worktree add ../sj-v1.3.0 v1.3.0
        python evals/release_delta/rescue_1m.py \
            --base-src ../sj-v1.2.2/src --head-src ../sj-v1.3.0/src \
            --out-dir <dir> --no-break-even
    (v1.3.0 has no break-even trigger; for a HEAD tree that has it, leave out
    --no-break-even.)
    Launch it with a Python 3.11+ that has ctx's dependencies installed: the arm
    workers and the price helper reuse sys.executable. The parent process is
    stdlib-only and never imports ctx. This runner does not read /proc; the
    environment record uses GNU `stat -f` and says "unavailable" where it is
    missing or fails.
    Writes <out-dir>/rescue_1m/{base,head}/cells/*.json (raw per-request rows and
    per-cell summaries) and <out-dir>/rescue_1m/summary.json (no absolute machine
    paths: ctx files are recorded relative to each arm's src, plus each arm's
    ctx.__version__). Measured runtime on a 4-core VM with --workers 3
    (3 parallel workers per arm, arms one after the other): 275-305 s for the
    trees above, 350-420 s for a HEAD tree with the break-even table. --samples is accepted for CLI uniformity and
    ignored (deterministic probe). --turns (default 360) exists for smoke tests only.

Arm environment (BASE worker, HEAD worker, price helper)
    Starts from os.environ, drops every CTX_*, PYTHON*, XDG_* and GIT_* variable, then
    sets: PATH (dirname(sys.executable) prepended when non-empty; so children resolve
    the interpreter's own bin first), PYTHONPATH=<arm src>, PYTHONDONTWRITEBYTECODE=1,
    CTX_SEARCH_ENGINE=python, CTX_MAP_ENGINE=builtin, CTX_CODE_ENGINE=ast, and a fresh
    per-cell dir as CTX_STATE_HOME, HOME, TMPDIR (deliberate: the worker's temp
    workspace lives there) with XDG_*_HOME below it. Children run with `-P` (no
    script-dir/cwd on sys.path) in a session of their own; on timeout or failure the
    whole process group is killed.

Limits
    Synthetic session (tool mix, sizes, 12% failed edits are assumptions), simulated
    usage (cache_read = unchanged message prefix, cache_creation = the rest; no TTL,
    no partial hits; the lookback accounting adds the 20-position reach and the
    5-minute lifetime of each entry, counted from the start of the last request that
    wrote or read it, with one breakpoint at the end of each request and one on the
    system prompt, which every request reads), HEAD's break definition and price
    table applied to both arms,
    only cache read+write dollars (output and uncached input excluded). No default
    or recommended --rescue-pct exists: 70 is the value the repo's rescue tests use,
    and the sign of the whole-session cost delta depends on it (see the 25/50/85
    rows). Quality effects of eliding more or fewer blocks are not measured: a
    model may re-read an elided file, which this synthetic session cannot show.
    The idle-gap schedule is an assumption, not a measured user pattern.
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
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

NAME = "rescue_1m"

SEED = 20261205
TURNS = 360
TARGET_FINAL_TOKENS = 900_000  # raw (un-rescued) prompt tokens at the last request
SYSTEM_BYTES = 60_000          # constant system prompt = 15,000 tokens at 4 B/token
BYTES_PER_TOKEN = 4            # ctx.textutil.estimate_tokens convention
# Rescue stubs embed rescue._stub_prefix(state_dir): the workspace-relative prefix
# '<LEDGER_DIR_NAME>/proxy' when the state dir is <workspace>/<LEDGER_DIR_NAME>/proxy (the
# `ctx wrap` layout), else the ABSOLUTE state-dir path, which would make stub size,
# prompt tokens and epoch counts depend on the host's temp path. The worker builds the
# real layout and checks the prefix (LEDGER_DIR_NAME is imported from ctx.sessiondir,
# never spelled here).
STATE_SUBDIR = "proxy"
WORKSPACE_ID = "ws"           # not "ws_...": no workspace store, stubs are file-backed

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
# HEAD-only cells for the opt-in break-even trigger (RescueState(break_even=True)):
# (model, beta, pct, mode, gaps). They are compared with HEAD's own threshold cells
# and with no rescue, in a second table; BASE has no break-even trigger.
BREAK_EVEN_CELLS = [
    ("claude-opus-5-5", False, 70.0, "break_even", False),
    ("claude-sonnet-5-5", False, 70.0, "break_even", False),
    ("claude-haiku-5-5", False, 70.0, "break_even", False),
    ("claude-sonnet-5-5", False, 25.0, "break_even", False),
    ("claude-sonnet-5-5", False, 0.0, "break_even", False),   # dead content only
    ("claude-sonnet-5-5", False, 70.0, "threshold", True),
    ("claude-sonnet-5-5", False, 70.0, "break_even", True),
    ("claude-sonnet-5-5", False, 0.0, "break_even", True),
]
# The lookback cache accounting (every cell): the API reads the newest cache entry
# that is still valid and lies within 20 positions of the request's breakpoint (a
# run of tool_use blocks is one position, and so is a run of tool_result blocks);
# entries sit at the ends of earlier requests. An entry is valid for CACHE_TTL_S
# from the start of the last request that wrote or read it (a read refreshes only
# the entry read). No entry in reach: only the system prompt is read. Synthetic
# clock: one request every REQUEST_EVERY_S seconds; in "gaps" cells an IDLE_S pause
# precedes every IDLE_EVERY-th request, past the 5-minute cache lifetime, so that
# request writes everything.
CACHE_LOOKBACK = 20
CACHE_TTL_S = 300
REQUEST_EVERY_S = 20
IDLE_EVERY = 40
IDLE_S = 600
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


def request_body(model: str, system: str, msgs: list[dict], *, cache_mark: bool = False) -> bytes:
    # compact JSON, as the real client sends it; with cache_mark, a 5-minute
    # cache_control marker on the last block, as Claude Code places it (the
    # break-even trigger reads the cache lifetime from it)
    if cache_mark and msgs:
        last = dict(msgs[-1])
        content = list(last["content"])
        content[-1] = dict(content[-1], cache_control={"type": "ephemeral"})
        last["content"] = content
        msgs = msgs[:-1] + [last]
    return json.dumps({"model": model, "max_tokens": 8192, "system": system, "messages": msgs},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _positions(m: dict) -> int:
    """Lookback positions one message takes: one per block, except that a run of
    tool_use (or tool_result) blocks is one. Elision keeps every block, so the
    raw message's count holds for the rewritten one too."""
    content = m.get("content")
    if not isinstance(content, list):
        return 1
    pos, last = 0, None
    for b in content:
        t = b.get("type") if isinstance(b, dict) else None
        if not (t in ("tool_use", "tool_result") and t == last):
            pos += 1
        last = t
    return max(pos, 1)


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


def worker(model: str, beta: bool, pct: float, out_path: str, prefix_break_path: str, turns: int,
           mode: str = "threshold", gaps: bool = False) -> None:
    """One (model, beta, pct, mode, gaps) cell, run inside an arm subprocess (ctx from that arm)."""
    import inspect

    import ctx
    from ctx.proxy import _Observer
    from ctx.rescue import RescueState, _is_private_state_dir, _stub_prefix
    from ctx.sessiondir import LEDGER_DIR_NAME

    pb = _load_prefix_break(prefix_break_path)
    structure = build_structure(SEED, turns)
    scale, msgs = calibrate(structure)
    system = _Text(SEED + 2).lines(SYSTEM_BYTES, numbered=False, tag="system")
    msg_bytes = [_msg_bytes(m) for m in msgs]
    cumpos = [0]
    for m in msgs:
        cumpos.append(cumpos[-1] + _positions(m))

    # The real `ctx wrap` layout: <workspace>/<LEDGER_DIR_NAME>/proxy, workspace in TMPDIR.
    workspace = Path(tempfile.mkdtemp(prefix="rescue1m-ws-"))
    try:
        state_dir = workspace / LEDGER_DIR_NAME / STATE_SUBDIR
        state_dir.mkdir(parents=True)
        stub_prefix = _stub_prefix(state_dir)
        if stub_prefix != f"{LEDGER_DIR_NAME}/{STATE_SUBDIR}":
            raise RuntimeError(f"rescue._stub_prefix returned {stub_prefix!r}, expected the "
                               f"workspace-relative {LEDGER_DIR_NAME}/{STATE_SUBDIR}")
        if _is_private_state_dir(state_dir):  # a 'ledgers' path component changes the stub text
            raise RuntimeError("the temp state dir reads as a private ledger dir (a 'ledgers' path "
                               "component); set TMPDIR to a path without one")
        obs = _Observer(state_dir, WORKSPACE_ID)
        sim_now = [0.0]
        if mode == "break_even":
            if "break_even" not in inspect.signature(RescueState).parameters:
                raise RuntimeError("this tree's RescueState has no break_even option: break-even cells "
                                   "need a tree that has it (or pass --no-break-even)")
            rs = RescueState(state_dir, pct, workspace_id=WORKSPACE_ID, break_even=True,
                             clock=lambda: sim_now[0])
        elif mode == "threshold":
            rs = RescueState(state_dir, pct, workspace_id=WORKSPACE_ID)
        else:
            raise RuntimeError(f"unknown mode {mode!r}")
        cache_marks = mode == "break_even" or gaps
        entries: list[int] = []  # lookback accounting: ends of earlier requests still cached
        used: dict[int, float] = {}  # each entry's last write or read (synthetic clock)
        prev_raw_tokens = 0

        rows: list[dict] = []
        prev_canon: list[bytes] | None = None
        prev_body: bytes | None = None
        first_rewritten_roundtrip_break = None
        context_limit_seen = None
        t0 = time.time()
        undeclared: list[dict] = []
        declared_listed = 0
        for k in range(1, turns + 1):
            n_msgs = 1 + 2 * k
            sub = msgs[:n_msgs]
            raw_bytes_msgs = sum(msg_bytes[:n_msgs])
            raw_tokens = (SYSTEM_BYTES + raw_bytes_msgs) // BYTES_PER_TOKEN
            body = request_body(model, system, sub, cache_mark=cache_marks)
            cold = gaps and k > 1 and k % IDLE_EVERY == 0
            sim_now[0] += REQUEST_EVERY_S + (IDLE_S if cold else 0)
            # The value the tree's own relay handler hands to maybe_rescue:
            # last_budget_pct where the proxy has it, else last_window_pct.
            win_in = getattr(obs, "last_budget_pct", obs.last_window_pct)
            ep0 = rs._epochs
            t_call = time.perf_counter_ns()
            new_body, n_elided = rs.maybe_rescue(body, win_in)
            rescue_ns = time.perf_counter_ns() - t_call
            ep1 = rs._epochs
            epoch_opened = ep1 > ep0
            trigger = (getattr(rs, "last_epoch", None) or "threshold") if epoch_opened else None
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
            # the same request under the lookback accounting (see CACHE_LOOKBACK)
            now = sim_now[0]
            if prev_canon is None or cold:
                entries, used = [], {}
                read_b, write_b = 0, prompt_tokens
                ref_read_b, ref_write_b = 0, raw_tokens
            else:
                entries = [e for e in entries if e <= diverge and now - used[e] <= CACHE_TTL_S]
                hit = max((e for e in entries if cumpos[n_msgs] - cumpos[e] <= CACHE_LOOKBACK), default=0)
                if hit:
                    used[hit] = now  # a read refreshes the entry it reads
                read_b = (SYSTEM_BYTES + sum(cur_msg_bytes[:hit])) // BYTES_PER_TOKEN
                write_b = prompt_tokens - read_b
                # no rescue: the previous request's end is one turn (3 positions) back
                ref_read_b, ref_write_b = prev_raw_tokens, raw_tokens - prev_raw_tokens
            full_rewrite_b = prev_canon is not None and not cold and read_b * BYTES_PER_TOKEN <= SYSTEM_BYTES
            # in bytes, then tokens: two floored token counts differ by 1 when nothing broke
            forced_b = 0 if (prev_canon is None or cold) else (
                max(0, sum(cur_msg_bytes[hit:]) - organic_bytes) // BYTES_PER_TOKEN)
            entries = entries[max(0, len(entries) - 31):] + [n_msgs]
            used[n_msgs] = now
            used = {e: used[e] for e in entries}
            prev_raw_tokens = raw_tokens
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
                "read_b": read_b, "write_b": write_b, "forced_b": forced_b, "full_rewrite_b": full_rewrite_b,
                "ref_read_b": ref_read_b, "ref_write_b": ref_write_b, "cold": cold,
                "trigger": trigger, "rescue_ns": rescue_ns,
            })
            prev_canon = cur_canon
            prev_body = new_body
            del body, sub

        elided_dir = state_dir / "elided"
        blobs = [p for p in elided_dir.glob("*") if p.is_file() and not p.name.startswith(".")] if elided_dir.exists() else []
        result = {
            "ctx_file": ctx.__file__, "ctx_version": ctx.__version__, "stub_prefix": stub_prefix,
            "model": model, "beta_1m_header": beta, "rescue_pct": pct, "mode": mode, "gaps": gaps,
            "scale": scale, "turns": turns,
            "context_limit_in_window_json": (context_limit_seen or {}).get("context_limit"),
            "window_known": (context_limit_seen or {}).get("window_known", "n/a (field absent in this tree)"),
            "elided_blob_count": len(blobs),
            "elided_blob_bytes": sum(p.stat().st_size for p in blobs),
            # frozen sets: block ids in trees after 1.3.2, positions before
            "rs_elided_tool_results": len(rs._elide_ids if hasattr(rs, "_elide_ids") else rs._elide),
            "rs_elided_tool_uses": len(rs._elide_tool_use_ids if hasattr(rs, "_elide_tool_use_ids")
                                       else rs._elide_tool_use),
            "final_epochs": rs._epochs,
            "degraded_reason": getattr(rs, "degraded_reason", "n/a (attribute absent in this tree)"),
            "raw_roundtrip_break_first_rewritten": first_rewritten_roundtrip_break,
            "undeclared_breaks": undeclared, "declared_listed": declared_listed,
            "wall_s": round(time.time() - t0, 1),
            "rows": rows,
        }
        Path(out_path).write_text(json.dumps(result))
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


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
                  "ctx_file": ctx.__file__, "ctx_version": ctx.__version__,
                  "total_cache_usd": tot, "forced_write_usd": forced, "forced_write_usd_base_rate": forced_base}))
"""


def _under(path: str, root: str) -> bool:
    return Path(os.path.realpath(path)).is_relative_to(os.path.realpath(root))


def _rel_under(path: str, root: str, what: str) -> str:
    """`path` relative to `root`, or RuntimeError if it is not under it."""
    if not _under(path, root):
        raise RuntimeError(f"{what}: ctx imported from {path!r}, not under {root!r}")
    return os.path.relpath(os.path.realpath(path), os.path.realpath(root))


def _arm_env(src: str, home: str) -> dict:
    """Clean child environment: os.environ minus CTX_*/PYTHON*/XDG_*/GIT_*, plus the documented set."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CTX_", "PYTHON", "XDG_", "GIT_"))}
    exe_dir = os.path.dirname(sys.executable)
    path = env.get("PATH", "")
    env["PATH"] = (exe_dir + os.pathsep + path) if exe_dir and path else (exe_dir or path)
    env.update({
        "PYTHONPATH": src, "PYTHONDONTWRITEBYTECODE": "1",
        "CTX_SEARCH_ENGINE": "python", "CTX_MAP_ENGINE": "builtin", "CTX_CODE_ENGINE": "ast",
        "CTX_STATE_HOME": os.path.join(home, "ctx-state"), "HOME": home, "TMPDIR": home,
        "XDG_STATE_HOME": os.path.join(home, "xdg-state"), "XDG_DATA_HOME": os.path.join(home, "xdg-data"),
        "XDG_CACHE_HOME": os.path.join(home, "xdg-cache"), "XDG_CONFIG_HOME": os.path.join(home, "xdg-config"),
    })
    return env


# ------------------------------------------------------------- subprocesses
_LIVE: set = set()
_LIVE_LOCK = threading.Lock()
_ABORT = threading.Event()


def _kill_group(p: subprocess.Popen) -> None:
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _kill_all_live() -> None:
    _ABORT.set()
    with _LIVE_LOCK:
        procs = list(_LIVE)
    for p in procs:
        _kill_group(p)


def _run(step: str, cmd: list[str], env: dict, timeout: int, input_text: str | None = None,
         cwd: str | None = None) -> str:
    """Run a child in its own session with a timeout; kill the whole process group on
    timeout, failure or interrupt. Returns stdout; failures are SystemExit naming `step`."""
    if _ABORT.is_set():
        raise SystemExit(f"{step}: not started, the run is being aborted")
    p = subprocess.Popen(cmd, env=env, cwd=cwd, text=True, start_new_session=True,
                         stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with _LIVE_LOCK:
        _LIVE.add(p)
    if _ABORT.is_set():  # an abort that ran between the check above and the add
        _kill_group(p)
    try:
        try:
            out, err = p.communicate(input_text, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(p)
            try:  # bounded: a setsid'd grandchild may still hold the pipes open
                p.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            raise SystemExit(f"{step}: timed out after {timeout}s") from None
        if p.returncode != 0:
            raise SystemExit(f"{step}: exited with status {p.returncode}: {(err or '')[-2000:]}")
        return out
    except BaseException:
        _kill_group(p)
        p.wait()
        raise
    finally:
        _kill_group(p)      # stray grandchildren of a clean exit, too
        with _LIVE_LOCK:
            _LIVE.discard(p)


def _price_helper(price_src: str, home: str, model: str, rows: list[dict]) -> dict:
    """Dollar conversion with HEAD's ctx.pricing (same table for both arms)."""
    payload = {"model": model, "rows": [{"read": r["read_tokens"], "write": r["written_tokens"],
                                         "forced": r["forced_tokens"]} for r in rows]}
    out = json.loads(_run(f"price helper ({model})", [sys.executable, "-P", "-c", _PRICE_CODE],
                          _arm_env(price_src, home), PRICE_TIMEOUT_S,
                          input_text=json.dumps(payload), cwd=home))
    out["ctx_file"] = _rel_under(out["ctx_file"], price_src, "price helper")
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
    # the lookback accounting (CACHE_LOOKBACK) of the same requests, and of no rescue
    price_b = _price_helper(price_src, home, res["model"], [
        {"read_tokens": r["read_b"], "written_tokens": r["write_b"], "forced_tokens": 0} for r in rows])
    ref_price_b = _price_helper(price_src, home, res["model"], [
        {"read_tokens": r["ref_read_b"], "written_tokens": r["ref_write_b"], "forced_tokens": 0} for r in rows])
    triggers: dict[str, int] = {}
    for r in declared_epochs:
        triggers[r["trigger"]] = triggers.get(r["trigger"], 0) + 1
    call_ms = sorted(r["rescue_ns"] / 1e6 for r in rows)
    final = rows[-1]
    peak = max(r["prompt_tokens"] for r in rows)
    # ASSUMED (hard-coded) true window, not read from any catalog: it only feeds the
    # requests_over_assumed_window counters below, which no summary row uses.
    assumed_window = 200_000 if res["model"] == "claude-sonnet-4-5" else 1_000_000
    return {
        "model": res["model"], "beta_1m_header": res["beta_1m_header"], "rescue_pct": res["rescue_pct"],
        "mode": res["mode"], "gaps": res["gaps"],
        "ctx_file": res["ctx_file"], "ctx_version": res["ctx_version"], "stub_prefix": res["stub_prefix"],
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
        "requests_over_assumed_window": sum(1 for r in rows if r["prompt_tokens"] > assumed_window),
        "requests_raw_over_assumed_window": sum(1 for r in rows if r["raw_tokens"] > assumed_window),
        "assumed_window": assumed_window,
        "median_diverge_msg_at_breaks": (sorted(r["diverge_msg"] for r in breaks)[len(breaks) // 2] if breaks else None),
        "mean_forced_tokens_per_break": (forced // len(breaks)) if breaks else 0,
        "raw_roundtrip_break_first_rewritten": res["raw_roundtrip_break_first_rewritten"],
        "degraded_reason": res["degraded_reason"],
        "price_row": price["row"], "price_matched": price["matched"],
        "price_cache_write_per_mtok": price["cache_write_per_mtok"],
        "price_cache_read_per_mtok": price["cache_read_per_mtok"],
        "price_long_context": price["long_context"], "price_ctx_file": price["ctx_file"],
        "price_ctx_version": price["ctx_version"],
        "lookback_total_cache_usd_read_plus_write": price_b["total_cache_usd"],
        "lookback_no_rescue_reference_cache_usd": ref_price_b["total_cache_usd"],
        "lookback_cache_write_tokens": sum(r["write_b"] for r in rows),
        "lookback_cache_read_tokens": sum(r["read_b"] for r in rows),
        "lookback_forced_cache_write_tokens": sum(r["forced_b"] for r in rows),
        "lookback_full_rewrite_requests": sum(1 for r in rows if r["full_rewrite_b"]),
        "cold_requests": sum(1 for r in rows if r["cold"]),
        "epoch_triggers": triggers,
        "maybe_rescue_ms_mean": round(sum(call_ms) / len(call_ms), 2),
        "maybe_rescue_ms_p95": round(call_ms[min(len(call_ms) - 1, (len(call_ms) * 95) // 100)], 2),
        "maybe_rescue_ms_max": round(call_ms[-1], 2),
        "worker_wall_s": res["wall_s"],
        "epoch_requests": [r["k"] for r in declared_epochs],
        "prompt_tokens_every_30": [[r["k"], r["prompt_tokens"], r["raw_tokens"]] for r in rows if r["k"] % 30 == 0],
    }


def _cell_tag(m: str, b: bool, p: float, mode: str, gaps: bool) -> str:
    return f"{m}-{int(b)}-{p:g}" + ("-be" if mode == "break_even" else "") + ("-gaps" if gaps else "")


def run_arm(arm: str, src: str, price_src: str, prefix_break_path: str, arm_dir: Path,
            workers: int, pcts: list[float], turns: int, extra: list[tuple] = ()) -> list[dict]:
    """All cells of one arm. Each cell = fresh worker subprocess, fresh state/HOME."""
    cells_dir = arm_dir / "cells"
    cells_dir.mkdir(parents=True, exist_ok=True)
    homes: list[str] = []
    cells = [(m, b, p, "threshold", False) for (m, b) in MODELS for p in pcts] + list(extra)

    def one(cell):
        m, b, p, mode, gaps = cell
        home = tempfile.mkdtemp(prefix="rescue1m-home-")   # fresh HOME/TMPDIR/CTX_STATE_HOME per cell
        homes.append(home)
        tag = _cell_tag(m, b, p, mode, gaps)
        raw_path = cells_dir / f"{tag}.raw.json"
        cmd = [sys.executable, "-P", os.path.abspath(__file__), "--worker", "--model", m, "--pct", str(p),
               "--turns", str(turns), "--wout", str(raw_path), "--prefix-break", prefix_break_path,
               "--mode", mode] + (["--beta"] if b else []) + (["--gaps"] if gaps else [])
        _run(f"{arm} worker {tag}", cmd, _arm_env(src, home), CELL_TIMEOUT_S, cwd=home)
        res = json.loads(raw_path.read_text())
        res["ctx_file"] = _rel_under(res["ctx_file"], src, f"{arm} worker {tag}")   # raw file keeps the absolute path
        s = summarize(res, price_src, home)
        (cells_dir / f"{tag}.summary.json").write_text(json.dumps(s, indent=1))
        return s

    ex = ThreadPoolExecutor(max_workers=workers)
    try:
        futs = [ex.submit(one, c) for c in cells]
        for f in as_completed(futs):
            f.result()                      # first failure aborts the whole arm now
        return [f.result() for f in futs]
    except BaseException:
        _kill_all_live()
        ex.shutdown(wait=True, cancel_futures=True)
        raise
    finally:
        ex.shutdown(wait=True)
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


def build_rows(base: list[dict], head: list[dict], turns: int, workers: int = 3) -> list[dict]:
    def idx(cells):
        return {(c["model"], bool(c["beta_1m_header"]), float(c["rescue_pct"])): c for c in cells
                if c.get("mode", "threshold") == "threshold" and not c.get("gaps")}
    B, H = idx(base), idx(head)
    pcts = sorted({k[2] for k in B})
    rows: list[dict] = []

    def add(name, unit, model, beta, pct, key, scale=None):
        cell = (model, beta, pct)
        if cell not in B:
            return
        if cell not in H:
            raise SystemExit(f"row {name!r}: cell {cell} exists in the base arm but not in the head arm")
        b, h = B[cell][key], H[cell][key]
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
        add(f"Rescue epochs opened over {turns} turns {tag}", "count", opus, False, P, "epochs")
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
        for m, lbl in ((opus, opus), (sonnet, sonnet), (haiku, f"{haiku} (long-context card)")):
            add(f"Whole-session cache read+write cost, 20-position lookback, {lbl} {tag}", "USD", m, False, P,
                "lookback_total_cache_usd_read_plus_write", 4)
        add(f"No-rescue reference cost, 20-position lookback, {sonnet} {tag}", "USD", sonnet, False, P,
            "lookback_no_rescue_reference_cache_usd", 4)
        add(f"Requests that rewrite the whole conversation, 20-position lookback {tag}", "count", opus, False, P,
            "lookback_full_rewrite_requests")
        add(f"Forced cache-write tokens, 20-position lookback {tag}", "tokens", opus, False, P,
            "lookback_forced_cache_write_tokens")
        add(f"maybe_rescue time per request, mean (timing, {workers} cells in parallel) {tag}", "ms", sonnet, False, P,
            "maybe_rescue_ms_mean")
        add(f"maybe_rescue time per request, p95 (timing, {workers} cells in parallel) {tag}", "ms", sonnet, False, P,
            "maybe_rescue_ms_p95")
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
        add(f"Sensitivity: whole-session cache read+write cost, 20-position lookback, {sonnet} {t}", "USD",
            sonnet, False, p, "lookback_total_cache_usd_read_plus_write", 4)
    return rows


def build_break_even_rows(head: list[dict]) -> list[dict]:
    """HEAD only: the break-even trigger against HEAD's threshold trigger at the
    same --rescue-pct, and against no rescue. Cells that were not run are skipped."""
    cells = {(c["model"], float(c["rescue_pct"]), c.get("mode", "threshold"), bool(c.get("gaps"))): c
             for c in head if not c["beta_1m_header"]}
    rows: list[dict] = []

    def num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    def add(name, unit, thr, be, ref=None, scale=None):
        if scale is not None:
            thr, be, ref = (round(v, scale) if num(v) else v for v in (thr, be, ref))
        rows.append({"name": name, "unit": unit, "threshold": thr, "break_even": be, "no_rescue": ref,
                     "change": _fmt_change(thr, be) if num(thr) and num(be) else "n/a"})

    def compare(model, pct, gaps, label):
        t = cells.get((model, pct, "threshold", gaps))
        b = cells.get((model, pct, "break_even", gaps))
        if b is None:
            return
        g = lambda c, k: None if c is None else c[k]  # noqa: E731
        add(f"{label}: epochs", "count", g(t, "epochs"), b["epochs"])
        add(f"{label}: epochs by trigger", "trigger: count", g(t, "epoch_triggers"), b["epoch_triggers"])
        add(f"{label}: first epoch request", "request #", g(t, "first_epoch_request"), b["first_epoch_request"])
        add(f"{label}: blocks elided", "blocks", g(t, "blocks_elided"), b["blocks_elided"])
        add(f"{label}: prefix-break requests", "count", g(t, "prefix_break_requests"), b["prefix_break_requests"])
        add(f"{label}: requests that rewrite the whole conversation (lookback)", "count",
            g(t, "lookback_full_rewrite_requests"), b["lookback_full_rewrite_requests"])
        add(f"{label}: forced cache-write tokens (lookback)", "tokens",
            g(t, "lookback_forced_cache_write_tokens"), b["lookback_forced_cache_write_tokens"])
        add(f"{label}: peak prompt", "tokens", g(t, "peak_prompt_tokens"), b["peak_prompt_tokens"],
            b["final_raw_prompt_tokens"])
        add(f"{label}: mean prompt", "tokens", g(t, "mean_prompt_tokens"), b["mean_prompt_tokens"])
        if not gaps:
            add(f"{label}: whole-session cache cost, per-message accounting", "USD",
                g(t, "total_cache_usd_read_plus_write"), b["total_cache_usd_read_plus_write"],
                b["no_rescue_reference_cache_usd_read_plus_write"], 4)
        add(f"{label}: whole-session cache cost, 20-position lookback", "USD",
            g(t, "lookback_total_cache_usd_read_plus_write"), b["lookback_total_cache_usd_read_plus_write"],
            b["lookback_no_rescue_reference_cache_usd"], 4)
        add(f"{label}: maybe_rescue time per request, mean (timing)", "ms",
            g(t, "maybe_rescue_ms_mean"), b["maybe_rescue_ms_mean"])
        add(f"{label}: maybe_rescue time per request, p95 (timing)", "ms",
            g(t, "maybe_rescue_ms_p95"), b["maybe_rescue_ms_p95"])

    for model, pct, gaps in sorted({(m, p, g) for (m, p, mode, g) in cells if mode == "break_even"},
                                   key=lambda x: (x[2], -x[1], x[0])):
        where = "idle gaps" if gaps else "no idle gaps"
        what = "dead content only" if pct == 0 else f"--rescue-pct {pct:g}"
        compare(model, pct, gaps, f"{model}, {what}, {where}")
    return rows


# ------------------------------------------------------------------ main / env
def _run_tool(name: str, args: list[str]) -> str:
    exe = shutil.which(name)
    if not exe:
        return "unavailable"
    try:
        p = subprocess.run([exe] + args, capture_output=True, text=True, timeout=20)
        if p.returncode != 0:
            return f"unavailable (exit {p.returncode})"
        return p.stdout.strip() or "unavailable"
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
    if not rows:
        print("no rows (check --pcts)")
        return
    wn = max(len(r["name"]) for r in rows)
    wb = max(len(s(r["base"])) for r in rows + [{"base": "base"}])
    wh = max(len(s(r["head"])) for r in rows + [{"head": "head"}])
    print(f"{'name':<{wn}}  {'unit':<14} {'base':>{wb}}  {'head':>{wh}}  change")
    for r in rows:
        print(f"{r['name']:<{wn}}  {r['unit']:<14} {s(r['base']):>{wb}}  {s(r['head']):>{wh}}  {r['change']}")


def _print_break_even_table(rows: list[dict]) -> None:
    def s(v):
        if v is None:
            return "-"
        if isinstance(v, dict):
            return ",".join(f"{k}:{n}" for k, n in sorted(v.items())) or "none"
        if isinstance(v, float):
            return f"{v:,.4f}"
        if isinstance(v, int) and not isinstance(v, bool):
            return f"{v:,}"
        return str(v)
    if not rows:
        return
    cols = ("threshold", "break_even", "no_rescue")
    wn = max(len(r["name"]) for r in rows)
    w = {c: max(len(c), *(len(s(r[c])) for r in rows)) for c in cols}
    print(f"\n{'name (HEAD only)':<{wn}}  {'unit':<14} " + "  ".join(f"{c:>{w[c]}}" for c in cols) + "  change")
    for r in rows:
        print(f"{r['name']:<{wn}}  {r['unit']:<14} " + "  ".join(f"{s(r[c]):>{w[c]}}" for c in cols)
              + f"  {r['change']}")


def _no_abs_paths(obj, where: str = "summary") -> None:
    """summary.json must carry no absolute machine paths."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            _no_abs_paths(v, f"{where}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _no_abs_paths(v, f"{where}[{i}]")
    elif isinstance(obj, str) and (obj.startswith("/") or (len(obj) > 2 and obj[1:3] == ":\\")):
        raise RuntimeError(f"{where} holds an absolute path: {obj!r}")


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
    ap.add_argument("--turns", type=int, default=TURNS,
                    help="session length in turns (default %(default)s); other values are for smoke tests only")
    ap.add_argument("--no-break-even", action="store_true",
                    help="skip the HEAD-only break-even cells (for a HEAD tree without RescueState(break_even=))")
    # internal worker mode
    ap.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--model", help=argparse.SUPPRESS)
    ap.add_argument("--beta", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--pct", type=float, help=argparse.SUPPRESS)
    ap.add_argument("--wout", help=argparse.SUPPRESS)
    ap.add_argument("--prefix-break", help=argparse.SUPPRESS)
    ap.add_argument("--mode", default="threshold", choices=("threshold", "break_even"), help=argparse.SUPPRESS)
    ap.add_argument("--gaps", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if sys.version_info < (3, 11):
        raise SystemExit("rescue_1m needs Python 3.11 or newer (use a 3.11+ interpreter that has ctx's dependencies)")
    if a.turns < 1:
        ap.error("--turns must be >= 1")
    if a.worker:
        worker(a.model, a.beta, a.pct, a.wout, a.prefix_break, a.turns, a.mode, a.gaps)
        return
    if not (a.base_src and a.head_src and a.out_dir):
        ap.error("--base-src, --head-src and --out-dir are required")

    load_before = _load()
    base_src = os.path.abspath(a.base_src)
    head_src = os.path.abspath(a.head_src)
    if os.path.realpath(base_src) == os.path.realpath(head_src):
        raise SystemExit(f"--base-src and --head-src resolve to the same directory ({os.path.realpath(base_src)}); "
                         "a release delta needs two different trees")
    for label, p in (("base", base_src), ("head", head_src)):
        if not os.path.isfile(os.path.join(p, "ctx", "__init__.py")):
            ap.error(f"--{label}-src {p!r} has no ctx/__init__.py")
    prefix_break = os.path.abspath(os.path.join(head_src, os.pardir, "evals", "prefix_break.py"))
    if not os.path.isfile(prefix_break):
        ap.error("HEAD tree has no evals/prefix_break.py (expected next to its src directory)")
    pcts = [float(x) for x in a.pcts.split(",") if x.strip()]
    if not pcts:
        ap.error("--pcts must name at least one percentage")
    if PRIMARY_PCT not in pcts:
        print(f"note: primary rescue-pct {PRIMARY_PCT:g} not in --pcts; only sensitivity rows will be produced",
              file=sys.stderr)
    out = Path(os.path.abspath(a.out_dir)) / NAME
    out.mkdir(parents=True, exist_ok=True)
    workers = max(1, min(a.workers, 8))

    t0 = time.time()
    cells = {}
    extra = [] if a.no_break_even else list(BREAK_EVEN_CELLS)
    for arm, src in (("base", base_src), ("head", head_src)):
        cells[arm] = run_arm(arm, src, head_src, prefix_break, out / arm, workers, pcts, a.turns,
                             extra if arm == "head" else [])
        print(f"[{arm}] {len(cells[arm])} cells done in {time.time() - t0:.0f}s", file=sys.stderr)

    # ctx files are recorded relative to the arm's src (the absolute under-src check
    # was done per cell by _rel_under); one file and one version per arm.
    ctx_files, ctx_versions = {}, {}
    for arm in ("base", "head"):
        files = sorted({c["ctx_file"] for c in cells[arm]})
        vers = sorted({c["ctx_version"] for c in cells[arm]})
        if len(files) != 1 or len(vers) != 1:
            raise SystemExit(f"{arm}: cells disagree on the imported ctx: files {files}, versions {vers}")
        ctx_files[arm], ctx_versions[arm] = files[0], vers[0]
    price_files = sorted({c["price_ctx_file"] for arm in cells for c in cells[arm]})
    price_versions = sorted({c["price_ctx_version"] for arm in cells for c in cells[arm]})
    if len(price_files) != 1 or len(price_versions) != 1:
        raise SystemExit(f"price helper imported ctx inconsistently: {price_files} {price_versions}")
    if ctx_versions["base"] == ctx_versions["head"]:
        print(f"warning: both arms report ctx.__version__ {ctx_versions['base']!r}; "
              "are --base-src and --head-src really two different releases?", file=sys.stderr)
    prefixes = sorted({c["stub_prefix"] for arm in cells for c in cells[arm]})
    if len(prefixes) != 1:
        raise SystemExit(f"cells used different stub prefixes: {prefixes}")

    rows = build_rows(cells["base"], cells["head"], a.turns, workers)
    be_rows = build_break_even_rows(cells["head"])
    summary = {
        "probe": NAME, "rows": rows, "break_even_rows": be_rows,
        "ctx_files": ctx_files, "ctx_versions": ctx_versions,
        "price_ctx_files": {"head_src": price_files[0]}, "price_ctx_version": price_versions[0],
        "environment": _environment(load_before),
        "inputs": {"seed": SEED, "turns": a.turns, "target_final_raw_prompt_tokens": TARGET_FINAL_TOKENS,
                   "system_bytes": SYSTEM_BYTES, "bytes_per_token": BYTES_PER_TOKEN,
                   "models": [{"model": m, "beta_1m_header": b} for m, b in MODELS],
                   "rescue_pcts": pcts, "primary_pct": PRIMARY_PCT,
                   "state_dir_layout": f"<temp workspace>/<LEDGER_DIR_NAME>/{STATE_SUBDIR}",
                   "stub_prefix": prefixes[0], "workspace_id": WORKSPACE_ID,
                   "defaults": {"keep_recent": 6, "min_block_bytes": 1024, "superseded_min_bytes": 512},
                   "break_even_cells": [{"model": m, "beta_1m_header": b, "rescue_pct": p, "mode": mo, "gaps": g}
                                        for (m, b, p, mo, g) in extra],
                   "lookback": {"positions": CACHE_LOOKBACK, "cache_ttl_s": CACHE_TTL_S,
                                "request_every_s": REQUEST_EVERY_S, "idle_every": IDLE_EVERY, "idle_s": IDLE_S},
                   "workers": workers,
                   "samples": "n/a (deterministic)", "runtime_s": round(time.time() - t0, 1)},
    }
    _no_abs_paths(summary)
    (out / "summary.json").write_text(json.dumps(summary, indent=1))
    _print_table(rows)
    _print_break_even_table(be_rows)
    print(f"\nctx_files: {ctx_files}  versions: {ctx_versions}\nsummary: {out / 'summary.json'}")


if __name__ == "__main__":
    main()
