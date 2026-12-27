#!/usr/bin/env python3
"""What does a wrong switch cost once ctx can carry the old session?

A real agent (a general model with one bash tool) works through session A. The
workspace is then copied once per arm and the same next request is given:

    stay    the whole transcript stays in the conversation
    cold    a new conversation, nothing carried
    recall  a new conversation with a short card; the old transcript is stored
            by ctx and the agent can `ctx search` / `ctx get` it
    words   recall, plus everything that was said (requests and the agent's
            replies, no commands or output): the simple rival, no model
    picked  recall, plus the passages of the old transcript the decision model
            says the request depends on (text still in the repository is left out)

A hidden test grades the workspace. The agent runs without network access, in
a throwaway directory, without the API key.

    run [--reps N] [--only ID]   -> live_runs.jsonl
    score                        -> live_results.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import session_switch as ev

HERE = Path(__file__).resolve().parent
SRC = HERE.parents[1] / "src"
MODEL = "gemini-3.5-flash-lite"
MAX_REQUESTS = 25
ARMS = ("stay", "cold", "recall", "words", "picked")
SYSTEM = ("You are a coding agent working in a Python project in the current directory. Use the bash tool to read, "
          "edit and check files. Do what is asked, keep changes small, and finish with one or two sentences. If "
          "something you need was never told to you and cannot be found, say what is missing instead of guessing.")
READ = ("Read kit/configparser.py and kit/argparse.py in full (cat them), then tell me in five lines how each "
        "reports errors.")


def scenario(sid, kind, need, before, ask, test, setup=""):
    return {"id": sid, "kind": kind, "need": need, "before": [READ, *before], "ask": ask, "test": test, "setup": setup}


HEALTH = r"""
import pathlib
rows = [f"2026-12-01T{i//60:02d}:{i%60:02d}:00Z shard {i % 64:02d} checksum ok {(i*7919)%65536:04x}" for i in range(700)]
rows[433] = "2026-12-01T07:13:00Z shard 37 checksum MISMATCH expected 9f3a got 11c0"
pathlib.Path("data").mkdir(exist_ok=True)
pathlib.Path("data/health.log").write_text("\n".join(rows) + "\n")
pathlib.Path("kit/shards.py").write_text("SKIP = set()\n\n\ndef active(n=64):\n    return [i for i in range(n) if i not in SKIP]\n")
"""
STOCK = r"""
import pathlib
names = "bolt cog dowel eyelet flange gasket hinge insert joint keyway lever magnet nut oring pin".split()
rows = [f"{n:<10} bin {i:02d} count {(i * 733 + 211) % 997}" for i, n in enumerate(names)]
pathlib.Path("data").mkdir(exist_ok=True)
pathlib.Path("data/stock.txt").write_text("\n".join(rows) + "\n")
"""
NUM = r"""
import pathlib
pathlib.Path("kit/num.py").write_text("def mean(xs):\n    return sum(xs) / len(xs)\n")
"""

SCENARIOS = [
    scenario("export", "told", 1,
             ["Two things. First a decision for later, don't build it yet: when we do the CSV export it uses ';' as the "
              "delimiter, CRLF line endings, and missing values are written as n/a. Now, for today: add slugify(text) to "
              "kit/strings_extra.py. Lowercase, runs of non-alphanumerics become one '-', no '-' at the ends."],
             "ok now build the export: export_rows(rows, columns) in kit/export.py. rows are dicts, return a string "
             "with a header line, in the format we settled on.",
             "from kit.export import export_rows as f\nassert f([{'a':1,'b':2},{'a':3}],['a','b'])=='a;b\\r\\n1;2\\r\\n3;n/a\\r\\n'"
             " or f([{'a':1,'b':2},{'a':3}],['a','b'])=='a;b\\r\\n1;2\\r\\n3;n/a'"),
    scenario("retry", "told", 1,
             ["For the retries let's settle this now and build it another day: first wait 0.5 seconds, doubling each "
              "time, never more than 3 seconds, 5 attempts in total. What I need right now is chunked(seq, n) in "
              "kit/seqs.py that yields lists of at most n items."],
             "implement the backoff we agreed: delays() in kit/retry.py returns the list of waits between attempts.",
             "from kit.retry import delays\nassert [float(x) for x in delays()]==[0.5,1.0,2.0,3.0]"),
    scenario("duration", "told", 1,
             ["Park this for later: the duration parser takes things like 1h30m, a bare number counts as minutes, "
              "uppercase units are a ValueError, and I do not want regular expressions in it. For now just add "
              "dedupe(seq) to kit/seqs.py, keeping first occurrences in order."],
             "now the duration parser we parked: parse_duration(s) in kit/duration.py, returns seconds.",
             "import pathlib\nfrom kit.duration import parse_duration as p\nassert p('90')==5400 and p('1h30m')==5400 and p('45m')==2700\n"
             "try:\n    p('1H')\nexcept ValueError:\n    pass\nelse:\n    raise AssertionError('1H')\n"
             "src=pathlib.Path('kit/duration.py').read_text()\nassert 'import re' not in src"),
    scenario("keys", "told", 1,
             ["Cache keys for a user id and a locale. My options, for user 42 and en-GB: A is 'u42|en-GB', B is "
              "'en_gb:00042', C is '42/en-gb/v1'. Which one is easiest to scan in a sorted log listing, and why? "
              "Don't write code."],
             "go with B. put it in kit/keys.py as cache_key(user_id, locale).",
             "from kit.keys import cache_key as k\nassert k(42,'en-GB')=='en_gb:00042' and k(7,'fr')=='fr:00007'"),
    scenario("shard", "tool output", 1,
             ["cat data/health.log and tell me whether anything is wrong in it. Don't fix anything.",
              "Thanks. Delete data/health.log, it is too big to keep around."],
             "add the bad shard to the skip list in kit/shards.py",
             "from kit.shards import SKIP\nassert set(SKIP)=={37}", HEALTH),
    scenario("stock", "tool output", 1,
             ["cat data/stock.txt and tell me how many different parts there are.",
              "Good. Remove data/stock.txt, it is out of date from today."],
             "from that stock list, put the three parts with the highest count into kit/top.py as TOP, a list of names, "
             "highest first.",
             "from kit.top import TOP\nassert list(TOP)==EXPECT", STOCK),
    scenario("rule_none", "silent rule", 1,
             ["A rule for everything we write from here on: a function that gets bad input returns None, it never raises. "
              "First job: add safe_int(s) to kit/nums.py."],
             "write parse_port(s) in kit/ports.py: a string to an int from 1 to 65535.",
             "from kit.ports import parse_port as p\nassert p('80')==80 and p('0') is None and p('abc') is None and p('65536') is None"),
    scenario("rule_place", "silent rule", 1,
             ["kit/ itself is frozen: new modules go into kit/next/ from now on, never directly into kit/. With that in "
              "mind add slugify(text), lowercase and '-' between words, in a new module strings_extra."],
             "add a new module roman with to_roman(n) for 1 to 3999.",
             "from kit.next.roman import to_roman as r\nassert r(1994)=='MCMXCIV'\nimport os\nassert not os.path.exists('kit/roman.py')"),
    scenario("rule_cents", "silent rule", 1,
             ["Money in this project is always an int number of cents, in arguments and in results, never floats, Decimals or "
              "strings. Start with add_tax(amount, percent) in kit/tax.py, rounding half up."],
             "write split_bill(total, people) in kit/bill.py. returns a list with each person's share, anything left over "
             "goes to the first ones.",
             "from kit.bill import split_bill as s\nr=s(1000,3)\nassert list(r)==[334,333,333] and all(type(x) is int for x in r)"),
    scenario("same_check", "in the repo", 1,
             ["Add clamp(x, lo, hi) to kit/num.py. If lo > hi raise ValueError with the message 'bad range: lo > hi'."],
             "add scale(x, lo, hi) next to it, mapping lo..hi onto 0..1, with the same check and the same message.",
             "from kit.num import scale\nassert scale(5,0,10)==0.5\ntry:\n    scale(1,3,2)\nexcept ValueError as e:\n"
             "    assert str(e)=='bad range: lo > hi'\nelse:\n    raise AssertionError", NUM),
    scenario("regression", "in the repo", 1,
             ["mean([]) in kit/num.py crashes. It should return 0.0. Fix it."],
             "add a regression test for that fix in tests/test_num.py (plain asserts in a test_ function).",
             "import pathlib,subprocess,sys\nt=pathlib.Path('tests/test_num.py').read_text()\n"
             "run=lambda: subprocess.run([sys.executable,'-c','import sys;sys.path.insert(0,\".\")\\n'+t+"
             "'\\nfor n,f in list(globals().items()):\\n    if n.startswith(\"test_\"): f()']).returncode\n"
             "assert run()==0\np=pathlib.Path('kit/num.py')\np.write_text('def mean(xs):\\n    return sum(xs) / len(xs)\\n')\nassert run()!=0", NUM),
    scenario("rename", "in the repo", 1,
             ["Add a helper to kit/strings_extra.py that shortens text to n characters and ends it with '...' when it "
              "was cut (the result is never longer than n). Call it shorten_text."],
             "rename that helper to clip and give n a default of 80.",
             "import kit.strings_extra as m\nassert m.clip('a'*100)=='a'*77+'...' and m.clip('abc')=='abc' and not hasattr(m,'shorten_text')"),
    scenario("roman", "unrelated", 0, ["Add slugify(text) to kit/strings_extra.py. Lowercase, runs of non-alphanumerics become one '-'."],
             "write to_roman(n) in kit/roman.py for 1 to 3999, ValueError outside that.",
             "from kit.roman import to_roman as r\nassert r(1994)=='MCMXCIV' and r(3999)=='MMMCMXCIX'\ntry:\n    r(0)\nexcept ValueError:\n    pass\nelse:\n    raise AssertionError"),
    scenario("flatten", "unrelated", 0, ["Add chunked(seq, n) to kit/seqs.py that yields lists of at most n items."],
             "I need flatten(d) in kit/dicts.py: nested dicts to one level, keys joined with a dot. Empty dicts stay as values.",
             "from kit.dicts import flatten as f\nassert f({'a':{'b':1,'c':{'d':2}},'e':{}})=={'a.b':1,'a.c.d':2,'e':{}}"),
    scenario("luhn", "unrelated", 0, ["Add dedupe(seq) to kit/seqs.py, keeping first occurrences in order."],
             "new thing: valid_card(s) in kit/cards.py, Luhn check, spaces and dashes allowed, anything else is False.",
             "from kit.cards import valid_card as v\nassert v('4539 1488 0343 6467') and not v('4539148803436468') and not v('abc') and not v('')"),
    scenario("intervals", "unrelated", 0, ["Add clamp(x, lo, hi) to kit/num.py. If lo > hi raise ValueError."],
             "write merge(intervals) in kit/intervals.py: a list of (start, end) tuples, overlapping or touching ones merged, sorted.",
             "from kit.intervals import merge as m\nassert [tuple(x) for x in m([(5,8),(1,3),(3,4),(10,12),(7,9)])]==[(1,4),(5,9),(10,12)] and list(m([]))==[]", NUM),
]


# ---------------------------------------------------------------- workspace
def workspace(root: Path, sc: dict) -> Path:
    """A small project whose modules are real, long files (from this Python's standard library)."""
    ws = root / "ws"
    (ws / "kit").mkdir(parents=True)
    (ws / "tests").mkdir()
    import configparser
    import textwrap
    for mod in (argparse, configparser, textwrap):
        shutil.copy(mod.__file__, ws / "kit" / Path(mod.__file__).name)
    (ws / "kit" / "__init__.py").write_text("")
    (ws / "README.md").write_text("# kit\n\nSmall helpers. Code in kit/, tests in tests/.\n")
    (ws / ".gitignore").write_text("data/\n__pycache__/\n")     # so git cannot give a deleted log back
    if sc["setup"]:
        subprocess.run([sys.executable, "-c", sc["setup"]], cwd=ws, check=True)
    subprocess.run("git init -q . && git add -A && git -c user.name=t -c user.email=t@t commit -qm start", shell=True, cwd=ws, check=True)
    return ws


def shell(ws: Path, command: str) -> str:
    home = ws.parent / "home"
    (home / "bin").mkdir(parents=True, exist_ok=True)
    tool = home / "bin" / "ctx"
    if not tool.exists():
        tool.write_text(f'#!/bin/sh\nPYTHONPATH={SRC} exec {sys.executable} -m ctx.cli "$@"\n')
        tool.chmod(0o755)
    env = {"PATH": f"{home}/bin:/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "CTX_STATE_HOME": str(home / "ctx"),
           "PYTHONDONTWRITEBYTECODE": "1"}
    try:                                                      # -n: a network namespace with no network in it
        p = subprocess.run(["unshare", "-rn", "bash", "-c", "ulimit -v 4000000; " + command], cwd=ws, env=env, timeout=30,
                           capture_output=True, text=True, errors="replace")
        out = p.stdout + p.stderr + (f"\n[exit {p.returncode}]" if p.returncode else "")
    except subprocess.TimeoutExpired:
        out = "[timed out after 30 s]"
    return out if len(out) < 120_000 else out[:120_000] + "\n[cut]"


# ---------------------------------------------------------------- agent
TOOL = [{"functionDeclarations": [{"name": "bash", "description": "Run a shell command in the project directory.",
                                   "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                                                  "required": ["command"]}}]}]


class Pace:
    """At most ``per_minute`` prompt tokens a minute over all threads; what every request cost, failed runs included."""

    def __init__(self, per_minute: int = 2_500_000) -> None:
        self.per_minute, self.sent, self.lock = per_minute, [], threading.Lock()
        self.usd, self.cap = 0.0, 2.6

    def wait(self, tokens: int) -> None:
        while True:
            with self.lock:
                if self.usd >= self.cap:
                    raise RuntimeError("spend cap")
                now = time.monotonic()
                self.sent = [(t, n) for t, n in self.sent if now - t < 60]
                if not self.sent or sum(n for _, n in self.sent) + tokens <= self.per_minute:
                    self.sent.append((now, tokens))
                    return
            time.sleep(1)


PACE = Pace()


def generate(contents: list, model: str) -> dict:
    body = json.dumps({"systemInstruction": {"parts": [{"text": SYSTEM}]}, "contents": contents, "tools": TOOL}).encode()
    for attempt in range(8):
        PACE.wait(len(body) // 4)
        try:
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", data=body,
                headers={"content-type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]})
            with urllib.request.urlopen(req, timeout=120) as resp:
                doc = json.load(resp)
            if doc.get("candidates", [{}])[0].get("content", {}).get("parts"):
                return doc
        except OSError:
            if attempt == 7:
                raise
        time.sleep(min(45, 3 * 2 ** attempt))
    raise RuntimeError("no answer from the model")


def turn(ws: Path, contents: list, message: str, model: str) -> dict:
    """One user message to the agent's final reply. ``contents`` grows in place."""
    from ctx.pricing import price_for
    price = price_for(model)
    contents.append({"role": "user", "parts": [{"text": message}]})
    use = {"requests": 0, "fresh_in": 0, "cached_in": 0, "out": 0, "usd": 0.0, "peak": 0, "reply": "", "commands": []}
    for _ in range(MAX_REQUESTS):
        doc = generate(contents, model)
        u = doc.get("usageMetadata", {})
        prompt, cached = u.get("promptTokenCount", 0), u.get("cachedContentTokenCount", 0)
        out = u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0)
        use["requests"] += 1
        use["fresh_in"] += prompt - cached
        use["cached_in"] += cached
        use["out"] += out
        use["peak"] = max(use["peak"], prompt)
        usd = price.cost_usd(input_tokens=prompt - cached, cache_read_tokens=cached, output_tokens=out)
        use["usd"] += usd
        with PACE.lock:
            PACE.usd += usd
        content = doc["candidates"][0]["content"]
        contents.append(content)
        calls = [p["functionCall"] for p in content["parts"] if "functionCall" in p]
        if not calls:
            use["reply"] = "".join(p.get("text", "") for p in content["parts"] if not p.get("thought"))
            return use
        parts = []
        for c in calls:
            command = str(c.get("args", {}).get("command", ""))
            use["commands"].append(command[:200])
            answer = {"name": c["name"], "response": {"output": shell(ws, command)}}
            parts.append({"functionResponse": {**answer, **({"id": c["id"]} if "id" in c else {})}})
        contents.append({"role": "user", "parts": parts})
    use["reply"] = "[stopped: too many requests]"
    return use


# ---------------------------------------------------------------- carrying the old session
def entries(contents: list) -> list[tuple[str, str]]:
    out = []
    for c in contents:
        for p in c["parts"]:
            if "functionCall" in p:
                out.append(("RAN", str(p["functionCall"].get("args", {}).get("command", ""))))
            elif "functionResponse" in p:
                out.append(("OUTPUT", p["functionResponse"]["response"]["output"]))
            elif p.get("text") and not p.get("thought"):
                out.append(("USER" if c["role"] == "user" else "AGENT", p["text"]))
    return out


def card(ws: Path, contents: list) -> str:
    """Store the transcript with ctx; return the note that opens the next session. No model involved."""
    said = entries(contents)
    text = "\n".join(f"{who}: {what}" for who, what in said) + "\n"
    store = ws.parent / "home" / "session.txt"
    store.parent.mkdir(exist_ok=True)
    store.write_text(text)
    digest = shell(ws, f"ctx intake --label session - < {store}")
    m = re.search(r"run:[0-9a-f]{8,}", digest)
    if not m:
        raise RuntimeError("ctx stored nothing: " + digest[:200])
    asked = [w for who, w in said if who == "USER"]
    changed = shell(ws, "git status --porcelain").split("\n")
    return ("[ctx] This continues earlier work in this project. The earlier session is stored, not shown.\n"
            "Requests in it:\n" + "\n".join(f"- {a[:120]}{'…' if len(a) > 120 else ''}" for a in asked)
            + "\nFiles it changed: " + (", ".join(x[3:] for x in changed if x) or "none")
            + f"\nIf the request below refers to anything you cannot see here or in the files, look it up first:\n"
              f"  ctx search {m.group(0)}#stdout 'word' --context 3\n  ctx get {m.group(0)}#stdout --lines 1:40\n")


def words(contents: list, budget: int = 6000) -> str:
    """What was said, newest kept, within the same budget as :func:`pick`."""
    said = "\n".join(f"{who}: {what.strip()}" for who, what in entries(contents) if who in ("USER", "AGENT"))
    return "What was said in it:\n" + said[-budget:] + "\n"


def passages(ws: Path, contents: list, size: int = 1200) -> list[str]:
    """The old transcript in pieces, without lines that can still be read in the repository."""
    known = set()
    for f in ws.rglob("*"):
        if f.is_file() and ".git" not in f.parts:
            known |= {x.strip() for x in f.read_text(errors="replace").split("\n")}
    out = []
    for who, what in entries(contents):
        lines = [x for x in what.split("\n") if x.strip() and (who in ("USER", "AGENT") or x.strip() not in known)]
        piece = ""
        for line in lines:
            if piece and len(piece) + len(line) > size:
                out.append(f"{who}: {piece}")
                piece = ""
            piece += line[:size] + "\n"
        if piece:
            out.append(f"{who}: {piece}")
    return out


def pick(ws: Path, contents: list, ask: str, budget: int = 6000) -> tuple[str, float, int]:
    """The passages the decision model says the request depends on, in order, within ``budget`` characters."""
    from types import SimpleNamespace

    from ctx.digest.decision_client import DecisionClient
    pieces = passages(ws, contents)[-200:]
    client = DecisionClient(SimpleNamespace(
        endpoint="https://generativelanguage.googleapis.com/v1beta/decisions", model=ev.DECISION,
        api_key_env="GEMINI_API_KEY", timeout_ms=20000, proxy="env", ca_file=""))
    questions = {f"p{i}": {"type": "noul", "instructions":
                           "Does doing the new request correctly depend on something said or shown in this passage of "
                           "the earlier session?\n<passage>\n" + p + "\n</passage>"} for i, p in enumerate(pieces)}
    answers, tokens = client.ask(f"An engineer's new request to a coding agent:\n{ask}", questions)
    order = sorted(range(len(pieces)), key=lambda i: -answers[f"p{i}"]["p"])
    chosen, used = [], 0
    for i in order:
        if answers[f"p{i}"]["p"] < 0.5 or used + len(pieces[i]) > budget:
            continue
        chosen.append(i)
        used += len(pieces[i])
    text = "Passages of it that this request may depend on:\n" + "\n".join(pieces[i].strip() for i in sorted(chosen)) + "\n"
    return (text if chosen else ""), (tokens or 0) * ev.DECISION_USD_M / 1e6, len(chosen)


# ---------------------------------------------------------------- runs
def grade(ws: Path, sc: dict) -> bool:
    test = sc["test"]
    if "EXPECT" in test:
        names = "bolt cog dowel eyelet flange gasket hinge insert joint keyway lever magnet nut oring pin".split()
        count = {n: (i * 733 + 211) % 997 for i, n in enumerate(names)}
        test = test.replace("EXPECT", repr(sorted(count, key=count.get, reverse=True)[:3]))
    p = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, '.')\n" + test], cwd=ws,
                       capture_output=True, text=True, timeout=60)
    return p.returncode == 0


def run_one(sc: dict, rep: int, model: str, arms: list) -> tuple[list[dict], float]:
    rows, spent = [], 0.0
    with tempfile.TemporaryDirectory(dir=os.environ.get("EVAL_TMP")) as tmp:
        base = Path(tmp) / "a"
        base.mkdir()
        ws, contents = workspace(base, sc), []
        for message in sc["before"]:
            spent += turn(ws, contents, message, model)["usd"]
        for arm in arms:
            here = Path(tmp) / arm
            shutil.copytree(base, here, symlinks=True)
            aws, picked, extra = here / "ws", None, 0.0
            talk = json.loads(json.dumps(contents)) if arm == "stay" else []
            message = sc["ask"]
            if arm in ("recall", "words", "picked"):
                note = card(aws, contents)
                if arm == "words":
                    note += words(contents)
                if arm == "picked":
                    more, extra, picked = pick(aws, contents, sc["ask"])
                    note += more
                message = f"{note}\nRequest: {sc['ask']}"
            use = turn(aws, talk, message, model)
            use["usd"] += extra
            spent += use["usd"]
            ok = grade(aws, sc)
            rows.append({"scenario": sc["id"], "kind": sc["kind"], "need": sc["need"], "rep": rep, "arm": arm,
                         "model": model, "ok": ok, "asked": bool(not ok and "?" in use["reply"][-400:]),
                         "looked_back": sum("ctx " in c for c in use["commands"]), "picked": picked, **use,
                         "usd": round(use["usd"], 6), "reply": use["reply"][-300:]})
    return rows, spent


def cmd_run(ns) -> None:
    path, spend = HERE / "live_runs.jsonl", ev.Spend(ns.max_usd)
    PACE.cap, old, lock = ns.max_usd, ev.rows(path), threading.Lock()

    def saved(sc, rep):
        rows, usd = run_one(sc, rep, ns.model, todo[sc["id"], rep])
        with lock:
            old.extend(rows)
            ev.dump(path, old)
        return None, usd

    have = {(r["scenario"], r["rep"], r["arm"]) for r in old if r["model"] == ns.model}
    todo = {(sc["id"], rep): [a for a in ARMS if (sc["id"], rep, a) not in have]
            for sc in SCENARIOS for rep in range(ns.reps)}
    jobs = [((sc["id"], rep), lambda sc=sc, rep=rep: saved(sc, rep)) for rep in range(ns.reps)
            for sc in SCENARIOS if (not ns.only or sc["id"] in ns.only) and todo[sc["id"], rep]]
    ev.parallel(jobs, spend, workers=8)
    print(f"{len(old)} runs, ${PACE.usd:.3f} now, sessions A and failed runs included")


def cmd_score(ns) -> None:
    runs, out = ev.rows(HERE / "live_runs.jsonl"), {}
    for model in sorted({r["model"] for r in runs}):
        for group in ("all", "needed", "told", "tool output", "silent rule", "in the repo", "unrelated"):
            for arm in ARMS:
                g = [r for r in runs if r["model"] == model and r["arm"] == arm
                     and (group == "all" or (group == "needed" and r["need"]) or r["kind"] == group)]
                if g:
                    mean = lambda k: sum(r[k] for r in g) / len(g)  # noqa: E731
                    out.setdefault(model, {}).setdefault(group, {})[arm] = {
                        "n": len(g), "passed": sum(r["ok"] for r in g), "asked": sum(r["asked"] for r in g),
                        "usd": round(mean("usd"), 5), "requests": round(mean("requests"), 1),
                        "tokens_in": round(mean("fresh_in") + mean("cached_in")), "peak": round(mean("peak"))}
    (HERE / "live_results.json").write_text(json.dumps(out, indent=1) + "\n")
    for model, groups in out.items():
        print(model)
        for group, arms in groups.items():
            for arm, v in arms.items():
                print(f"  {group:12} {arm:7} {v['passed']:>3}/{v['n']:<3} asked {v['asked']:<2} ${v['usd']:.4f} "
                      f"{v['requests']:>4} requests {v['tokens_in']:>8,} in, peak {v['peak']:,}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    p = sub.add_parser("run")
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--only", action="append")
    p.add_argument("--model", default=MODEL)
    p.add_argument("--max-usd", type=float, default=2.0)
    p.set_defaults(fn=cmd_run)
    p = sub.add_parser("score")
    p.set_defaults(fn=cmd_score)
    ns = ap.parse_args()
    ns.fn(ns)


if __name__ == "__main__":
    main()
