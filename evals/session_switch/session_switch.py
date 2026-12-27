#!/usr/bin/env python3
"""Can a decision model tell when the next request no longer needs the session?

Offline test of one judgement: given the last requests of a session, the files
it touched and the next request, does the next request need the old context?
Nothing here changes ctx; see evals/session-switch-2026-12-27.md for results.

    build    boundaries from git history (the label is which files the next
             commit changed) -> boundaries.jsonl
    rewrite  the next commit's subject as a casual chat request, written by a
             small general model that is not told the label
    ask      the decision model and a general model, answers -> answers.jsonl
    score    thresholds from the dev repo, results on the others -> results.json

``ask`` and ``rewrite`` send the text to the Gemini API ($GEMINI_API_KEY).
Give them public history only. Both stop at --max-usd and never ask twice.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import math
import os
import random
import re
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))
WINDOW = 3            # commits that stand for the session so far
SEED = 20261227
DECISION = "gemini-decision-2"
# USD per million tokens (input, output). The decision price is Google's list
# price (docs/WAITING.md); general models are priced from ctx.pricing.
DECISION_USD_M = 0.10
SKIP = re.compile(r"^(merge|bump|release|version|revert|chore\(release|build\(deps|chore\(deps)", re.I)
NOT_CODE = re.compile(r"(^|/)(CHANGELOG|README|LICENSE)[^/]*$|\.(md|lock|csv|svg|png|jpg|gif|snap)$"
                      r"|(^|/)(package-lock\.json|Cargo\.toml|package\.json|pyproject\.toml|pnpm-lock\.yaml)$|^docs/", re.I)

QUESTIONS = {
    "relation": {"type": "choice",
                 "instructions": "How does the new request relate to the session so far?",
                 "criteria": {
                     "continues": "it continues, corrects, tests or extends the earlier work, or refers back to it",
                     "same_area": "it is a separate piece of work in the same part of the code",
                     "unrelated": "it is a different piece of work in another part of the code"}},
    "reread": {"type": "noul",
               "instructions": "To do the new request, will the engineer have to read or change any of the "
                               "files already touched in this session?"},
    "depends": {"type": "noul",
                "instructions": "Would someone who sees only the new request and the repository, but not this "
                                "session, lack something they need to do it?"},
}


def rows(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []


def dump(path: Path, data: list[dict]) -> None:
    path.write_text("".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n" for r in data))


# ---------------------------------------------------------------- build
def commits(repo: str, ref: str) -> list[dict]:
    out = subprocess.run(["git", "-C", repo, "log", "--no-merges", "--no-renames", "--author-date-order", "--reverse",
                          "--name-only", "--format=%x01%h%x02%s", ref],
                         check=True, capture_output=True, text=True).stdout
    found = []
    for block in out.split("\x01")[1:]:
        head, _, names = block.partition("\n")
        sha, _, subject = head.partition("\x02")
        files = [f for f in names.split("\n") if f.strip()]
        found.append({"sha": sha, "subject": subject.strip(), "files": files,
                      "code": [f for f in files if not NOT_CODE.search(f)]})
    return [c for c in found if c["code"] and len(c["code"]) <= 15 and not SKIP.match(c["subject"])]


def boundaries(name: str, split: str, log: list[dict]) -> list[dict]:
    result = []
    for i in range(WINDOW, len(log)):
        prev, nxt = log[i - WINDOW:i], log[i]
        touched = list(dict.fromkeys(f for c in reversed(prev) for f in c["code"]))
        shared = [f for f in nxt["code"] if f in touched]
        result.append({"id": f"{name}:{nxt['sha']}", "repo": name, "split": split, "source": "git",
                       "prev": [c["subject"] for c in prev], "files": touched[:20],
                       "new": nxt["subject"], "need": int(bool(shared)),
                       "shared": len(shared), "next_files": len(nxt["code"])})
    return result


def cmd_build(ns) -> None:
    rng, picked = random.Random(SEED), []
    for spec in ns.repo:                      # split:name:path:ref:count
        split, name, path, ref, count = spec.split(":")
        found = boundaries(name, split, commits(path, ref))
        chosen = rng.sample(found, min(int(count), len(found)))
        print(f"{name}: {len(found)} boundaries, need {sum(b['need'] for b in found) / len(found):.0%}, took {len(chosen)}")
        picked += chosen
    for i, r in enumerate(rows(HERE / "hand_cases.jsonl")):
        picked.append({**r, "id": f"hand:{i:02d}", "repo": "hand", "split": "hand", "source": "hand"})
    dump(HERE / "boundaries.jsonl", picked)


# ---------------------------------------------------------------- models
class Spend:
    def __init__(self, cap: float) -> None:
        self.cap, self.usd = cap, 0.0

    def add(self, usd: float) -> None:
        self.usd += usd

    @property
    def over(self) -> bool:
        return self.usd >= self.cap


def general(model: str, prompt: str) -> tuple[str, float]:
    from ctx.pricing import price_for
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        data=json.dumps(body).encode(), headers={"content-type": "application/json",
                                                 "x-goog-api-key": os.environ["GEMINI_API_KEY"]})
    with urllib.request.urlopen(req, timeout=90) as resp:
        doc = json.load(resp)
    use = doc.get("usageMetadata", {})
    price = price_for(model)
    usd = price.cost_usd(input_tokens=use.get("promptTokenCount", 0),
                         output_tokens=use.get("candidatesTokenCount", 0) + use.get("thoughtsTokenCount", 0))
    return doc["candidates"][0]["content"]["parts"][0]["text"], usd


def context(b: dict, text: str) -> str:
    """The new request comes last: ctx's decider keeps the END of its input."""
    return ("A coding agent's session so far.\nRequests, oldest first:\n"
            + "\n".join(f"- {p}" for p in b["prev"])
            + "\nFiles touched:\n" + "\n".join(f"- {f}" for f in b["files"])
            + f"\n\nThe engineer's new request:\n{text}")


def decision(b: dict, text: str) -> tuple[dict, float]:
    from ctx.digest.decision_client import DecisionClient
    client = DecisionClient(SimpleNamespace(
        endpoint="https://generativelanguage.googleapis.com/v1beta/decisions", model=DECISION,
        api_key_env="GEMINI_API_KEY", timeout_ms=20000, proxy="env", ca_file=""))
    answers, tokens = client.ask(context(b, text), QUESTIONS)
    rel = answers["relation"]["probabilities"]
    return ({"continues": rel["continues"], "related": 1 - rel["unrelated"],
             "reread": answers["reread"]["p"], "depends": answers["depends"]["p"]},
            (tokens or 0) * DECISION_USD_M / 1e6)


def judged_by_general(model: str):
    def run(b: dict, text: str) -> tuple[dict, float]:
        raw, usd = general(model, context(b, text) + "\n\n" + QUESTIONS["reread"]["instructions"]
                           + "\nAlso: " + QUESTIONS["depends"]["instructions"]
                           + '\nAnswer as JSON with probabilities from 0 to 1: {"reread": p, "depends": p}')
        doc = json.loads(raw)
        return {"reread": float(doc["reread"]), "depends": float(doc["depends"])}, usd
    return run


def parallel(jobs: list, spend: Spend, workers: int = 24) -> list:
    """Run ``(key, fn)`` jobs; failures are printed and left out, so a rerun asks them again."""
    done, failed = [], Counter()

    def one(job):
        key, fn = job
        if spend.over:
            return key, None, "spend cap"
        for attempt in range(3):
            try:
                t0 = time.monotonic()
                value, usd = fn()
                spend.add(usd)
                return key, (value, usd, round(time.monotonic() - t0, 3)), None
            except Exception as exc:  # noqa: BLE001 -- counted and reported
                why = f"{type(exc).__name__}: {str(exc)[:80]}"
                time.sleep(2 * (attempt + 1))
        return key, None, why

    with cf.ThreadPoolExecutor(workers) as pool:
        for key, value, why in pool.map(one, jobs):
            if why:
                failed[why] += 1
            else:
                done.append((key, value))
    for why, n in failed.items():
        print(f"  {n} failed: {why}", file=sys.stderr)
    return done


REWRITE = """A developer is working with a coding agent in one chat. Their earlier requests, oldest first:
{prev}

Their next piece of work is described by this commit subject:
{new}

Write the message the developer would type in the same chat to ask for that work. One or two short, informal
sentences, before the work is done. Do not name files. Keep only what a developer would know beforehand.
Answer as JSON: {{"message": "..."}}"""


def cmd_rewrite(ns) -> None:
    data, spend = rows(HERE / "boundaries.jsonl"), Spend(ns.max_usd)

    def job(b):
        def run():
            raw, usd = general(ns.model, REWRITE.format(prev="\n".join(f"- {p}" for p in b["prev"]), new=b["new"]))
            return json.loads(raw)["message"].strip(), usd
        return run

    todo = [(b["id"], job(b)) for b in data if b["source"] == "git" and "chat" not in b]
    done = {k: v[0] for k, v in parallel(todo, spend)}
    for b in data:
        if b["id"] in done:
            b["chat"] = done[b["id"]]
    dump(HERE / "boundaries.jsonl", data)
    print(f"rewrote {len(done)} of {len(todo)}, ${spend.usd:.4f}")


def texts(b: dict) -> list[tuple[str, str]]:
    return [("hand", b["new"])] if b["source"] == "hand" else \
        [("subject", b["new"])] + ([("chat", b["chat"])] if "chat" in b else [])


def cmd_ask(ns) -> None:
    path, spend = HERE / "answers.jsonl", Spend(ns.max_usd)
    old = rows(path)
    have = {(r["id"], r["form"], r["judge"], r["input"]) for r in old}
    fn = decision if ns.judge == DECISION else judged_by_general(ns.judge)
    todo = []
    for b in rows(HERE / "boundaries.jsonl"):
        for form, text in texts(b):
            if ns.form and form not in ns.form:
                continue
            key = (b["id"], form, ns.judge, hashlib.sha256(context(b, text).encode()).hexdigest()[:12])
            if key not in have:
                todo.append((key, lambda b=b, text=text: fn(b, text)))
    done = parallel(todo[:ns.limit], spend)
    for (bid, form, judge, digest), (scores, usd, sec) in done:
        old.append({"id": bid, "form": form, "judge": judge, "input": digest,
                    "scores": {k: round(v, 4) for k, v in scores.items()}, "usd": round(usd, 7), "s": sec})
    dump(path, old)
    print(f"{ns.judge}: asked {len(done)} of {len(todo)}, ${spend.usd:.4f}")


# ---------------------------------------------------------------- score
STOP = set("a an and are as at be by do does for from has have how i in into is it its my new not now of on or our "
           "out so that the their then this to too up we what when where which why with you your add fix make update "
           "use can could please should also".split())


def words(text: str) -> set[str]:
    split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    out = set()
    for w in re.findall(r"[a-z][a-z0-9]+", split.lower()):
        for end in ("ing", "ed", "es", "s"):
            if w.endswith(end) and len(w) - len(end) >= 3:
                w = w[: -len(end)]
                break
        if w not in STOP:
            out.add(w)
    return out


def matching(b: dict, text: str) -> dict[str, float]:
    """The free rules: words the request shares with the files or with the whole session."""
    mine = words(text)
    names = words(" ".join(b["files"]))
    said = names | words(" ".join(b["prev"]))
    n = max(1, len(mine))
    return {"file_words": len(mine & names) / n, "all_words": len(mine & said) / n,
            "all_count": float(len(mine & said))}


def auc(pairs: list[tuple[float, int]]) -> float:
    """Chance that a needed session scores above a free one (ties count half), from ranks."""
    order, below, wins, n_pos = sorted(pairs), 0, 0.0, 0
    i = 0
    while i < len(order):
        j = i
        while j < len(order) and order[j][0] == order[i][0]:
            j += 1
        pos = sum(y for _, y in order[i:j])
        neg = j - i - pos
        wins += pos * (below + neg / 2)
        below, n_pos, i = below + neg, n_pos + pos, j
    return wins / (n_pos * below) if n_pos and below else math.nan


def cut_for(pairs: list[tuple[float, int]], max_wrong: float) -> float:
    """The largest cut c for which 'new session when score < c' drops at most ``max_wrong`` of the needed ones."""
    needed = [s for s, y in pairs if y]
    best = -math.inf
    for c in sorted({s for s, _ in pairs}) + [math.inf]:
        if sum(s < c for s in needed) <= max_wrong * len(needed):
            best = c
    return best


def rates(pairs: list[tuple[float, int]], cut: float) -> dict:
    needed, free = [s for s, y in pairs if y], [s for s, y in pairs if not y]
    wrong, right = sum(s < cut for s in needed), sum(s < cut for s in free)
    return {"wrong_new": wrong, "needed": len(needed), "right_new": right, "free": len(free)}


def interval(pairs_a: list, pairs_b: list | None = None, n: int = 2000) -> tuple[float, float]:
    """95% bootstrap over boundaries: AUC of a, or a minus b on the same boundaries."""
    rng, got = random.Random(SEED), []
    for _ in range(n):
        idx = [rng.randrange(len(pairs_a)) for _ in pairs_a]
        value = auc([pairs_a[i] for i in idx]) - (auc([pairs_b[i] for i in idx]) if pairs_b else 0.0)
        if not math.isnan(value):
            got.append(value)
    got.sort()
    return round(got[int(0.025 * len(got))], 3), round(got[int(0.975 * len(got)) - 1], 3)


def tokens_saved(items: list[tuple[bool, dict]], transcript: int, later: int, ratio: float = 25.0,
                 carry: int = 20_000, per_file: int = 10_000) -> int:
    """Mean saving per boundary against always staying, in tokens read from cache, under ASSUMED sizes: a new
    session starts with ``carry`` tokens and re-reads ``per_file`` for each shared file (at most the transcript).
    ``ratio`` is the cache write price over the read price (25: Sonnet 5.5, 5-minute caching). The cache is
    warm; what the agent forgets, beyond the re-read, costs nothing here."""
    total = 0.0
    for new, b in items:
        if new:
            size = min(transcript, carry + per_file * b.get("shared", 0))
            total += later * (transcript - size) - ratio * size
    return round(total / max(1, len(items)))


def cmd_score(ns) -> None:
    data = {b["id"]: b for b in rows(HERE / "boundaries.jsonl")}
    scored: dict[tuple[str, str], dict[tuple[str, str], dict]] = {}   # (judge, form) -> id -> scores
    spent: dict[str, list] = {}
    for b in data.values():
        for form, text in texts(b):
            scored.setdefault(("word matching", form), {})[b["id"]] = matching(b, text)
    for r in rows(HERE / "answers.jsonl"):
        scored.setdefault((r["judge"], r["form"]), {})[r["id"]] = r["scores"]
        spent.setdefault(r["judge"], []).append((r["usd"], r["s"]))

    def pairs(judge, form, split, signal):
        got = scored.get((judge, form), {})
        return [(got[i][signal], data[i]["need"]) for i in sorted(got) if data[i]["split"] == split]

    out: dict = {"counts": {}, "forms": {}, "by_repo": {}, "assumed_tokens_saved": {}, "cost": {}}
    for split in ("dev", "test", "hand"):
        s = [b for b in data.values() if b["split"] == split]
        out["counts"][split] = {"n": len(s), "need": sum(b["need"] for b in s)}
    judges = sorted({j for j, _ in scored})
    for form in ("subject", "chat"):
        table = out["forms"].setdefault(form, {})
        chosen = {}
        for judge in judges:
            if (judge, form) not in scored:
                continue
            signals = list(next(iter(scored[judge, form].values())))
            dev_auc = {s: round(auc(pairs(judge, form, "dev", s)), 3) for s in signals}
            best = max(signals, key=lambda s: dev_auc[s])
            chosen[judge] = best
            dev, test = pairs(judge, form, "dev", best), pairs(judge, form, "test", best)
            hand = pairs(judge, "hand", "hand", best)
            cut = cut_for(dev, ns.max_wrong)
            table[judge] = {"dev_auc_by_signal": dev_auc, "signal": best, "cut": cut,
                            "test_auc": round(auc(test), 3), "test_auc_95": interval(test),
                            "test": rates(test, cut), "hand_auc": round(auc(hand), 3), "hand": rates(hand, cut),
                            "test_auc_all_signals": {s: round(auc(pairs(judge, form, "test", s)), 3) for s in signals}}
        tests = [b for b in data.values() if b["split"] == "test"]
        cut, got = table[DECISION]["cut"], scored[DECISION, form]
        says_new = {b["id"]: got[b["id"]][chosen[DECISION]] < cut for b in tests}
        out["by_repo"][form] = {
            repo: {"auc": round(auc([(got[b["id"]][chosen[DECISION]], b["need"]) for b in some]), 3),
                   **rates([(got[b["id"]][chosen[DECISION]], b["need"]) for b in some], cut)}
            for repo in sorted({b["repo"] for b in tests}) for some in [[b for b in tests if b["repo"] == repo]]}
        out["assumed_tokens_saved"][form] = {
            f"transcript {t}, {h} later requests": {
                "always new": tokens_saved([(True, b) for b in tests], t, h),
                "decision model": tokens_saved([(says_new[b["id"]], b) for b in tests], t, h),
                "perfect": tokens_saved([(not b["need"], b) for b in tests], t, h)}
            for t in (50_000, 150_000) for h in (10, 30)}
        base = pairs("word matching", form, "test", chosen["word matching"])
        for judge in chosen:
            other = pairs(judge, form, "test", chosen[judge])
            if judge != "word matching" and len(other) == len(base):
                table[judge]["test_auc_minus_matching_95"] = interval(other, base)
    for judge, seen in spent.items():
        secs = sorted(s for _, s in seen)
        out["cost"][judge] = {"calls": len(seen), "usd": round(sum(u for u, _ in seen), 4),
                              "median_s": secs[len(secs) // 2], "p90_s": secs[int(0.9 * len(secs))]}
    (HERE / "results.json").write_text(json.dumps(out, indent=1, default=str) + "\n")
    print(json.dumps(out, indent=1, default=str))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    p = sub.add_parser("build")
    p.add_argument("repo", nargs="+", help="split:name:path:ref:count, split is dev or test")
    p.set_defaults(fn=cmd_build)
    p = sub.add_parser("rewrite")
    p.add_argument("--model", default="gemini-3.5-flash-lite")
    p.add_argument("--max-usd", type=float, default=0.25)
    p.set_defaults(fn=cmd_rewrite)
    p = sub.add_parser("ask")
    p.add_argument("--judge", default=DECISION)
    p.add_argument("--form", action="append", choices=["subject", "chat", "hand"])
    p.add_argument("--limit", type=int)
    p.add_argument("--max-usd", type=float, default=0.25)
    p.set_defaults(fn=cmd_ask)
    p = sub.add_parser("score")
    p.add_argument("--max-wrong", type=float, default=0.05, help="share of needed sessions the dev cut may drop")
    p.set_defaults(fn=cmd_score)
    ns = ap.parse_args()
    ns.fn(ns)


if __name__ == "__main__":
    main()
