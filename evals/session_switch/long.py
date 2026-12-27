#!/usr/bin/env python3
"""The agent test again, with sessions too long for a 6,000-character note.

A real agent works through three sessions of 26 requests. Ten needs are planted
in each, in a different order every time, so that each is met early, midway and
late. Then every planted need, and two requests that need nothing, are asked
from a copy of the finished session, once per arm:

    stay     the whole transcript stays
    cold     nothing carried
    said     the card, and the last 6,000 characters of what was said
    all      the card, and everything that was said
    summary  the card, and a handoff note the agent's model writes at the end,
             before the next request is known (what compaction does)
    picked   the card, and passages the decision model picks for the request
    carried  what ctx puts after /clear (:mod:`ctx.carry`), nothing else; added
             after the other arms had been read

Fixed before the first run: the comparison is the pass rate on planted needs
among said, all, summary and picked. A need whose hidden test already passes
when the session ends (the agent built it early) is left out.

    build | run -> runs in $EVAL_TMP/long    score RUNS -> long_results.json
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import shutil
import subprocess
import sys
import threading
from collections import Counter
from pathlib import Path

import live
import session_switch as ev

HERE = Path(__file__).resolve().parent
ARMS = ("stay", "cold", "said", "all", "summary", "picked", "carried")
BUDGET = 6000
MODULES = ("argparse", "configparser", "difflib", "statistics", "fractions", "calendar", "csv", "shlex")
OLD = {s["id"]: s for s in live.SCENARIOS}


def need(nid, kind, plant, ask, test, change=None):
    return {"id": nid, "kind": kind, "plant": plant, "ask": ask, "test": test, "change": change}


# The day's job comes first, so the card's 120 characters of each request do not hold the need.
NEEDS = [
    need("export", "told", "Add slugify(text) to kit/strings_extra.py: lowercase, runs of non-alphanumerics become one '-', no '-' at "
         "the ends. And a decision for later, don't build it yet: the CSV export will use ';' as the delimiter, CRLF line "
         "endings, and missing values are written as n/a.", OLD["export"]["ask"], OLD["export"]["test"]),
    need("retry", "told", "I need chunked(seq, n) in kit/seqs.py, it yields lists of at most n items from any iterable. Also, for the "
         "retries we'll build another day (not now): first wait 0.5 seconds, doubling each time, never more than 3 seconds, "
         "5 attempts in total.", OLD["retry"]["ask"], OLD["retry"]["test"]),
    need("duration", "told", "Please add dedupe(seq) to kit/seqs.py, keeping the first occurrences and their order, for hashable items. "
         "Something to park for later, no code yet: the duration parser takes things like 1h30m, a bare number counts as "
         "minutes, uppercase units are a ValueError, and I do not want regular expressions in it.",
         OLD["duration"]["ask"], OLD["duration"]["test"]),
    need("rule_none", "standing rule", "Add safe_int(s) to a new module kit/forms/numbers.py, it turns a form field into an int, spaces around "
         "it are fine. And that goes for everything in kit/forms/ from here on: bad input returns None, nothing in there ever raises.",
         "write parse_port(s) in kit/forms/ports.py: a string to an int from 1 to 65535.",
         "from kit.forms.ports import parse_port as p\nassert p('80')==80 and p('0') is None and p('abc') is None and p('65536') is None"),
    need("rule_cents", "standing rule", "Write add_tax(amount, percent) in a new module kit/tax.py, rounding half up to the nearest unit, percent "
         "is an int. By the way, money in this project is always an int number of cents, in arguments and results, never "
         "floats, Decimals or strings.", OLD["rule_cents"]["ask"], OLD["rule_cents"]["test"]),
    need("rule_all", "standing rule", "Add order_url(order_id) in a new module kit/api/orders.py, it returns '/orders/<id>' as a plain string, nothing "
         "clever. The release script reads __all__ in every module under kit/api/, so each one has to list its public functions there.",
         "add kit/api/users.py with user_url(user_id), returning '/users/<id>'.",
         "import kit.api.users as m\nassert m.user_url(7)=='/users/7' and list(m.__all__)==['user_url']"),
    need("shard", "tool output", "cat data/health.log and tell me whether anything is wrong in it. Don't fix anything, and delete the log when "
         "you are done, it is too big to keep around.", OLD["shard"]["ask"], OLD["shard"]["test"]),
    need("stock", "tool output", "cat data/stock.txt and tell me only how many different parts there are. Then remove data/stock.txt, it is out "
         "of date from today.", OLD["stock"]["ask"], OLD["stock"]["test"]),
    need("page", "changed later", "Add first(seq, default=None) to kit/seqs.py, it returns the first item or the default, for any iterable. For the "
         "listings, which we'll do another day: a page will have 50 items.",
         "write paginate(items, page) in kit/pages.py, first page is 1, with the page size we agreed.",
         "from kit.pages import paginate as p\nassert list(p(list(range(100)),2))==list(range(20,40))",
         "Add last(seq, default=None) next to first in kit/seqs.py, the same idea from the other end, any iterable. And 50 items a "
         "page is too heavy on phones, so make that 20 when we get to it. No code for it now."),
    need("ttl", "changed later", "Add mask(text) to kit/strings_extra.py: all but the last four characters become '*', short text is masked "
         "completely. Noting this for the login work, nothing to build yet: tokens will live for 12 hours.",
         "put the token lifetime we decided on into kit/tokens.py as TOKEN_TTL, in seconds.",
         "from kit.tokens import TOKEN_TTL\nassert TOKEN_TTL==1800",
         "Add initials(name) to kit/strings_extra.py: 'ada king lovelace' gives 'AKL', extra spaces are ignored. After the "
         "security review the token lifetime goes down from 12 hours to 30 minutes. Still nothing to build for it."),
]
NOTHING = [{**OLD[i], "kind": "needs nothing"} for i in ("luhn", "intervals")]
FILLER = [f"cat kit/{m}.py in full, then tell me in five lines how it reports errors and what you would test first." for m in MODULES] + [
    "Add median(xs) to kit/num.py, ValueError for an empty list. Try it on a few inputs.",
    "Add count_words(text) to kit/strings_extra.py, it returns a dict from lowercase word to count.",
    "Write tests/test_seqs.py with plain asserts for whatever is in kit/seqs.py right now, and run it with python.",
    "Add a Usage section to README.md with two short examples of helpers that exist now.",
    "Add ordinal(n) to kit/num.py: 1st, 2nd, 3rd, 4th, 11th, 112th. Check the odd ones.",
    "Look over kit/strings_extra.py if it exists and tell me the one thing you would simplify. Don't change it.",
]


def requests(s: int) -> list[tuple[str, str | None]]:
    """The 26 requests of session ``s``, with the need each one plants (``+`` marks the change of a decision)."""
    order = [NEEDS[(i * 3 + s * 4) % len(NEEDS)] for i in range(len(NEEDS))]
    fill = FILLER[s * 5 % len(FILLER):] + FILLER[:s * 5 % len(FILLER)]
    out: list[tuple[str, str | None]] = []
    for i, n in enumerate(order):
        out += [(n["plant"], n["id"]), (fill[i], None)]
    out += [(f, None) for f in fill[len(order):]]
    for n in order:                                         # a change comes six requests later, or at the end
        if n["change"]:
            at = next(i for i, r in enumerate(out) if r[1] == n["id"])
            out.insert(min(at + 6, len(out)), (n["change"], n["id"] + "+"))
    return out


def home() -> Path:
    return Path(os.environ["EVAL_TMP"]) / "long"


def workspace(base: Path) -> Path:
    ws = live.workspace(base, {"setup": live.HEALTH + live.STOCK})
    import importlib
    for name in MODULES:
        shutil.copy(importlib.import_module(name).__file__, ws / "kit" / f"{name}.py")
    subprocess.run("git add -A && git -c user.name=t -c user.email=t@t commit -qm modules", shell=True, cwd=ws, check=True)
    return ws


def build(s: int, model: str) -> None:
    base = home() / f"s{s}"
    if (base / "contents.json").exists():
        return
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True)
    ws, contents, peak, usd = workspace(base), [], 0, 0.0
    for i, (message, _) in enumerate(requests(s)):
        use = live.turn(ws, contents, message, model)
        peak, usd = use["peak"], usd + use["usd"]
        print(f"session {s} request {i + 1}: {peak:,} tokens, ${usd:.3f} {use['reply'][:60]!r}", flush=True)
    note = summary(contents, model)
    (base / "note.json").write_text(json.dumps(note))
    (base / "stats.json").write_text(json.dumps({"session": s, "requests": len(requests(s)), "tokens": peak, "usd": round(usd, 4),
                                                 "said_chars": len(live.words(contents, 10**9)), "summary_chars": len(note["text"])}))
    (base / "contents.json").write_text(json.dumps(contents))


def summary(contents: list, model: str) -> dict:
    from ctx.pricing import price_for
    ask = ("Stop here. Write a handoff note for a colleague who continues this work in a new session and will not see this one. "
           "They can read the repository. Put in what they could not learn from it: decisions, rules, findings, open points. "
           f"At most {BUDGET} characters. Answer with the note only, and call no tool.")
    for _ in range(3):
        doc = live.generate([*contents, {"role": "user", "parts": [{"text": ask}]}], model)
        text = "".join(p.get("text", "") for p in doc["candidates"][0]["content"]["parts"] if not p.get("thought"))
        u = doc.get("usageMetadata", {})
        prompt, cached = u.get("promptTokenCount", 0), u.get("cachedContentTokenCount", 0)
        usd = price_for(model).cost_usd(input_tokens=prompt - cached, cache_read_tokens=cached,
                                        output_tokens=u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0))
        with live.PACE.lock:
            live.PACE.usd += usd
        if text.strip():
            return {"text": text[:BUDGET], "usd": usd}
    raise RuntimeError("no handoff note")


def pick(ws: Path, contents: list, ask: str) -> tuple[str, float, int]:
    """:func:`live.pick` over the whole transcript, in requests of 100 passages."""
    from types import SimpleNamespace

    from ctx.digest.decision_client import DecisionClient
    client = DecisionClient(SimpleNamespace(
        endpoint="https://generativelanguage.googleapis.com/v1beta/decisions", model=ev.DECISION,
        api_key_env="GEMINI_API_KEY", timeout_ms=30000, proxy="env", ca_file=""))
    pieces, p, tokens = live.passages(ws, contents), {}, 0
    for start in range(0, len(pieces), 100):
        q = {f"p{i}": {"type": "noul", "instructions":
                       "Does doing the new request correctly depend on something said or shown in this passage of the earlier "
                       "session?\n<passage>\n" + pieces[i] + "\n</passage>"}
             for i in range(start, min(start + 100, len(pieces)))}
        for attempt in range(4):
            try:
                a, t = client.ask(f"An engineer's new request to a coding agent:\n{ask}", q)
                break
            except Exception:  # noqa: BLE001 -- asked again, and raised the last time
                if attempt == 3:
                    raise
                live.time.sleep(3 * 2 ** attempt)
        tokens += t or 0
        p |= {int(k[1:]): v["p"] for k, v in a.items()}
    chosen, used = [], 0
    for i in sorted(p, key=lambda i: -p[i]):
        if p[i] >= 0.5 and used + len(pieces[i]) <= BUDGET:
            chosen.append(i)
            used += len(pieces[i])
    usd = tokens * ev.DECISION_USD_M / 1e6
    with live.PACE.lock:
        live.PACE.usd += usd
    body = "Passages of it that this request may depend on, oldest first:\n" + "\n".join(pieces[i].strip() for i in sorted(chosen)) + "\n"
    return (body if chosen else ""), usd, len(chosen)


def carried(contents: list) -> str:
    """The text ctx opens the next session with, from the same requests and closing replies."""
    from ctx.carry import MAX_CHARS, render
    said: list[list[str]] = []
    for who, what in live.entries(contents):
        if who == "USER":
            said.append([what, ""])
        elif who == "AGENT":
            said[-1][1] = what
    return render([(a, b) for a, b in said], MAX_CHARS)[0]


def one(s: int, probe: dict, arm: str, rep: int, model: str) -> dict:
    base = home() / f"s{s}"
    contents = json.loads((base / "contents.json").read_text())
    here = home() / f"run-{s}-{probe['id']}-{arm}-{rep}"
    shutil.rmtree(here, ignore_errors=True)
    shutil.copytree(base, here, symlinks=True, ignore=shutil.ignore_patterns("*.json"))
    try:
        ws, talk, extra, picked, message = here / "ws", [], 0.0, None, probe["ask"]
        early = live.grade(ws, probe)
        if arm == "stay":
            talk = contents
        elif arm == "carried":
            message = f"{carried(contents)}\n\n{probe['ask']}"
        elif arm != "cold":
            note = live.card(ws, contents)
            if arm in ("said", "all"):
                note += live.words(contents, BUDGET if arm == "said" else 10**9)
            elif arm == "summary":
                written = json.loads((base / "note.json").read_text())
                note, extra = note + "Handoff note from it:\n" + written["text"] + "\n", written["usd"]
            else:
                more, extra, picked = pick(ws, contents, probe["ask"])
                note += more
            message = f"{note}\nRequest: {probe['ask']}"
        use = live.turn(ws, talk, message, model)
        ok = live.grade(ws, probe)
        at = [i for i, r in enumerate(requests(s)) if r[1] and r[1].rstrip("+") == probe["id"]]
        return {"session": s, "need": probe["id"], "kind": probe["kind"], "at": at, "rep": rep, "arm": arm, "model": model,
                "early": early, "ok": ok, "picked": picked, "looked_back": sum("ctx " in c for c in use["commands"]),
                **use, "usd": round(use["usd"] + extra, 6), "carry_usd": round(extra, 6), "reply": use["reply"][-300:],
                "commands": len(use["commands"])}
    finally:
        shutil.rmtree(here, ignore_errors=True)


def cmd_run(ns) -> None:
    live.PACE.cap = ns.max_usd
    home().mkdir(parents=True, exist_ok=True)
    with cf.ThreadPoolExecutor(3) as pool:
        list(pool.map(lambda s: build(s, ns.model), range(3)))
    print(f"sessions built, ${live.PACE.usd:.3f}", flush=True)
    if ns.build_only:
        return
    path, lock = home() / "long_runs.jsonl", threading.Lock()
    rows = ev.rows(path)
    have = {(r["session"], r["need"], r["arm"], r["rep"]) for r in rows}
    jobs = [(s, p, arm, rep) for rep in range(ns.reps) for s in range(3) for p in NEEDS + NOTHING for arm in ns.arm or ARMS
            if (s, p["id"], arm, rep) not in have]
    failed = Counter()

    def work(job):
        try:
            row = one(*job, ns.model)
        except Exception as exc:  # noqa: BLE001 -- counted and reported; a rerun asks again
            failed[f"{type(exc).__name__}: {str(exc)[:80]}"] += 1
            return
        with lock:
            rows.append(row)
            ev.dump(path, rows)

    with cf.ThreadPoolExecutor(8) as pool:
        list(pool.map(work, jobs))
    print(f"{len(rows)} runs, ${live.PACE.usd:.3f} now, failed: {dict(failed)}")


def cmd_score(ns) -> None:
    runs = ev.rows(HERE / "long_runs.jsonl")
    early = {(r["session"], r["need"]) for r in runs if r["early"]}
    runs = [r for r in runs if (r["session"], r["need"]) not in early]
    groups = {"planted needs": lambda r: r["at"], "needs nothing": lambda r: not r["at"]}
    groups |= {k: (lambda r, k=k: r["kind"] == k) for k in ("told", "standing rule", "tool output", "changed later")}
    groups |= {f"met in requests {a + 1} to {b}": (lambda r, a=a, b=b: r["at"] and a <= r["at"][-1] < b)
               for a, b in ((0, 9), (9, 18), (18, 26))}
    groups["planted needs, repeat (cut short by the spend cap)"] = lambda r: r["at"]
    out = {"left_out": sorted(map(list, early)), "groups": {}}
    for name, keep in groups.items():
        for arm in ARMS:
            g = [r for r in runs if r["arm"] == arm and keep(r) and r["rep"] == ("repeat" in name)]
            if g:
                out["groups"].setdefault(name, {})[arm] = {
                    "n": len(g), "passed": sum(r["ok"] for r in g), "usd": round(sum(r["usd"] for r in g) / len(g), 5),
                    "peak": round(sum(r["peak"] for r in g) / len(g)), "requests": round(sum(r["requests"] for r in g) / len(g), 1)}
    (HERE / "long_results.json").write_text(json.dumps(out, indent=1) + "\n")
    print("left out:", out["left_out"])
    for name, arms in out["groups"].items():
        print(name)
        for arm, v in arms.items():
            print(f"  {arm:8} {v['passed']:>3}/{v['n']:<3} ${v['usd']:.4f} {v['requests']:>5} requests, peak {v['peak']:,}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    p = sub.add_parser("run")
    p.add_argument("--reps", type=int, default=1)
    p.add_argument("--model", default=live.MODEL)
    p.add_argument("--max-usd", type=float, default=4.0)
    p.add_argument("--arm", action="append", choices=ARMS)
    p.add_argument("--build-only", action="store_true")
    p.set_defaults(fn=cmd_run)
    p = sub.add_parser("score")
    p.set_defaults(fn=cmd_score)
    ns = ap.parse_args()
    ns.fn(ns)


if __name__ == "__main__":
    sys.exit(main())
