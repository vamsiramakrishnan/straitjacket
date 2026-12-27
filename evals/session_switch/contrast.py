#!/usr/bin/env python3
"""Second round: show the decision model what ELSE the request could be about.

Round one listed only the session's own files. Here the request is also run as
a search over the repository as it stood just before the work, and the model
chooses between the session's files and the best files outside it.

    build    boundaries with search hits and history features -> v2.jsonl
    rewrite  chat form of the new boundaries
    ask      -> v2_answers.jsonl
    shipped  the text ctx's shadow log sends (no rival files) -> v2_shipped.jsonl
    score    fit on the dev repos, one look at the fresh ones -> v2_results.json

Everything a boundary carries was knowable before the next commit: earlier
commits' messages, the parent commit's tree, and earlier labels in that repo.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import math
import random
import re
import subprocess
from pathlib import Path

import session_switch as ev

HERE = Path(__file__).resolve().parent
RIVALS = 12
SIGNALS = ("edit", "commit", "choice", "file_max", "file_gap", "search_share", "search_top", "churn", "habit")


def git(repo: str, *args: str) -> str:
    p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, errors="replace")
    if p.returncode not in (0, 1):            # git grep exits 1 for no match
        raise RuntimeError(p.stderr[:200])
    return p.stdout


def commits(repo: str, ref: str) -> list[dict]:
    out = git(repo, "log", "--no-merges", "--no-renames", "--author-date-order", "--reverse", "--name-only",
              "--format=%x01%H%x02%s%x02%b%x03", ref)
    found = []
    for block in out.split("\x01")[1:]:
        head, _, names = block.partition("\x03")
        sha, subject, body = head.split("\x02", 2)
        body = " ".join(x for x in body.split("\n") if not re.match(r"^[A-Z][A-Za-z-]+: ", x))[:500].strip()
        files = [f for f in names.split("\n") if f.strip()]
        found.append({"sha": sha, "subject": subject.strip(), "body": body,
                      "code": [f for f in files if not ev.NOT_CODE.search(f)]})
    return [c for c in found if c["code"] and len(c["code"]) <= 15 and not ev.SKIP.match(c["subject"])]


def search(repo: str, sha: str, text: str) -> dict[str, float]:
    """Files of ``sha`` that match the request's words, by rarity; a word in the path counts twice more."""
    terms = sorted(ev.words(text), key=len, reverse=True)[:10]
    tree = [f for f in git(repo, "ls-tree", "-r", "--name-only", sha).split("\n") if f and not ev.NOT_CODE.search(f)]
    n, scores = len(tree), {}
    in_path = {f: ev.words(f) for f in tree}
    for term in terms:
        hits = {x.partition(":")[2] for x in git(repo, "grep", "-I", "-l", "-i", "-F", term, sha).split("\n") if x}
        hits = {f for f in hits if f in in_path}
        named = {f for f in tree if term in in_path[f]}
        for group, weight in ((hits, 1.0), (named, 2.0)):
            if group:
                idf = math.log(1 + n / len(group))
                for f in group:
                    scores[f] = scores.get(f, 0.0) + weight * idf
    return scores


def boundary(args: tuple) -> dict:
    name, split, path, log, i, texts = args
    prev, nxt = log[i - ev.WINDOW:i], log[i]
    touched = list(dict.fromkeys(f for c in reversed(prev) for f in c["code"]))
    shared = [f for f in nxt["code"] if f in touched]
    recent = log[max(0, i - 50):i]
    churn = {f: sum(f in c["code"] for c in recent) / len(recent) for f in touched}
    habit = [any(f in {g for c in log[j - ev.WINDOW:j] for g in c["code"]} for f in log[j]["code"])
             for j in range(max(ev.WINDOW, i - 20), i)]
    b = {"id": f"{name}:{nxt['sha'][:9]}", "repo": name, "split": split, "source": "git",
         "prev": [c["subject"] for c in prev], "did": [c["body"] for c in prev], "files": touched[:20],
         "new": nxt["subject"], "need": int(bool(shared)), "shared": len(shared), "next_files": len(nxt["code"]),
         "churn": round(max(churn.values()), 3), "habit": round((sum(habit) + 1) / (len(habit) + 2), 3)}
    if texts:
        b["chat"] = texts
    return {**b, "_path": path, "_parent": prev[-1]["sha"]}


def add_search(b: dict) -> dict:
    scores = search(b["_path"], b["_parent"], b["chat"])
    mine = max((scores.get(f, 0.0) for f in b["files"]), default=0.0)
    others = sorted(((s, f) for f, s in scores.items() if f not in b["files"]), reverse=True)[:RIVALS]
    top = others[0][0] if others else 0.0
    b = {k: v for k, v in b.items() if not k.startswith("_")}
    return {**b, "rivals": [f for _, f in others], "search_share": round(mine / (mine + top), 3) if mine + top else 0.5,
            "search_top": round(sum(s < mine for s, _ in others) / max(1, len(others)), 3)}


def cmd_build(ns) -> None:
    rng, picked = random.Random(ev.SEED + 1), []
    old = {b["id"].split(":")[0] + ":" + b["id"].split(":")[1][:7]: b.get("chat") for b in ev.rows(HERE / "boundaries.jsonl")
           if b["source"] == "git"}
    for spec in ns.repo:
        split, name, path, ref, count = spec.split(":")
        log = commits(path, ref)
        index = list(range(ev.WINDOW, len(log)))
        keep = [i for i in index if f"{name}:{log[i]['sha'][:7]}" in old]
        rest = [i for i in index if i not in set(keep)]
        take = sorted(keep + rng.sample(rest, max(0, min(int(count) - len(keep), len(rest)))))
        got = [boundary((name, split, path, log, i, old.get(f"{name}:{log[i]['sha'][:7]}"))) for i in take]
        print(f"{name}: {len(got)} of {len(index)}, need {sum(b['need'] for b in got) / len(got):.0%}")
        picked += got
    spend = ev.Spend(ns.max_usd)

    def job(b):
        def run():
            raw, usd = ev.general(ns.model, ev.REWRITE.format(prev="\n".join(f"- {p}" for p in b["prev"]), new=b["new"]))
            return json.loads(raw)["message"].strip(), usd
        return run

    done = {k: v[0] for k, v in ev.parallel([(b["id"], job(b)) for b in picked if "chat" not in b], spend)}
    for b in picked:
        b.setdefault("chat", done.get(b["id"], ""))
    picked = [b for b in picked if b["chat"]]
    with cf.ProcessPoolExecutor(4) as pool:
        ev.dump(HERE / "v2.jsonl", list(pool.map(add_search, picked, chunksize=8)))
    print(f"rewrites ${spend.usd:.4f}")


def noul(text: str) -> dict:
    return {"type": "noul", "instructions": text}


def ask(b: dict) -> tuple[dict, float]:
    from types import SimpleNamespace

    from ctx.digest.decision_client import DecisionClient
    client = DecisionClient(SimpleNamespace(
        endpoint="https://generativelanguage.googleapis.com/v1beta/decisions", model=ev.DECISION,
        api_key_env="GEMINI_API_KEY", timeout_ms=20000, proxy="env", ca_file=""))
    did = [p + (f" ({d})" if d else "") for p, d in zip(b["prev"], b["did"])]
    text = ("A coding agent's session so far.\nRequests, oldest first, and what was done:\n"
            + "\n".join(f"- {x}" for x in did)
            + "\nFiles touched in this session:\n" + "\n".join(f"- {f}" for f in b["files"])
            + "\nOther files in the repository that match the new request:\n" + "\n".join(f"- {f}" for f in b["rivals"])
            + f"\n\nThe engineer's new request:\n{b['chat']}")
    files = [("s", f) for f in b["files"]] + [("r", f) for f in b["rivals"]]
    # a fixed shuffle, so that a file's place in the list says nothing about its group
    random.Random(b["id"]).shuffle(files)
    names = {f"o{i}": pair for i, pair in enumerate(files)}
    q = {"edit": noul("Will the code change for the new request touch at least one of the files touched in this session?"),
         "commit": noul("Will a commit for the new request probably include an edit to one of the files touched in this session?"),
         "main": {"type": "choice", "instructions": "Which file will the engineer mainly edit for the new request?",
                  "criteria": {**{k: f for k, (_, f) in names.items()}, "none": "a new file, or one not listed here"}}}
    q |= {k: noul(f"Will the engineer edit {f} to do the new request?") for k, (_, f) in names.items()}
    a, tokens = client.ask(text, q)
    p = a["main"]["probabilities"]
    mine = [a[k]["p"] for k, (g, _) in names.items() if g == "s"]
    theirs = [a[k]["p"] for k, (g, _) in names.items() if g == "r"] or [0.0]
    return ({"edit": a["edit"]["p"], "commit": a["commit"]["p"],
             "choice": sum(p[k] for k, (g, _) in names.items() if g == "s"),
             "file_max": max(mine), "file_gap": (max(mine) - max(theirs) + 1) / 2}, (tokens or 0) * ev.DECISION_USD_M / 1e6)


def cmd_ask(ns) -> None:
    path, spend = HERE / "v2_answers.jsonl", ev.Spend(ns.max_usd)
    old = ev.rows(path)
    have = {r["id"] for r in old}
    todo = [(b["id"], lambda b=b: ask(b)) for b in ev.rows(HERE / "v2.jsonl") if b["id"] not in have]
    for bid, (scores, usd, sec) in ev.parallel(todo[:ns.limit], spend):
        old.append({"id": bid, "scores": {k: round(min(1.0, v), 4) for k, v in scores.items()}, "usd": round(usd, 7), "s": sec})
    ev.dump(path, old)
    print(f"{len(old)} answers, ${spend.usd:.4f} now")


def shipped(b: dict) -> tuple[dict, float]:
    """P(yes) of both questions for the request exactly as :mod:`ctx.session_shadow` sends it."""
    from types import SimpleNamespace

    from ctx.decider import build_input
    from ctx.digest.decision_client import DecisionClient
    from ctx.session_shadow import evidence, questions
    client = DecisionClient(SimpleNamespace(
        endpoint="https://generativelanguage.googleapis.com/v1beta/decisions", model=ev.DECISION,
        api_key_env="GEMINI_API_KEY", timeout_ms=20000, proxy="env", ca_file=""))
    text, _ = build_input(evidence(list(zip(b["prev"], b["did"])), b["files"], b["chat"]), 6000)
    a, tokens = client.ask(text, questions())
    return {k: round(v["p"], 4) for k, v in a.items()}, (tokens or 0) * ev.DECISION_USD_M / 1e6


def cmd_shipped(ns) -> None:
    path, spend = HERE / "v2_shipped.jsonl", ev.Spend(ns.max_usd)
    old = ev.rows(path)
    have = {r["id"] for r in old}
    todo = [(b["id"], lambda b=b: shipped(b)) for b in ev.rows(HERE / "v2.jsonl") if b["id"] not in have]
    old += [{"id": bid, "p": p, "usd": round(usd, 7), "s": sec} for bid, (p, usd, sec) in ev.parallel(todo, spend)]
    ev.dump(path, old)
    print(f"{len(old)} answers, ${spend.usd:.4f} now")


# ---------------------------------------------------------------- score
def lg(p: float) -> float:
    p = min(max(p, 0.005), 0.995)
    return math.log(p / (1 - p))


def fit(xs: list[list[float]], ys: list[int], l2: float = 0.02, steps: int = 400):
    """Logistic regression on standardised inputs, by gradient descent."""
    k, n = len(xs[0]), len(xs)
    mu = [sum(x[j] for x in xs) / n for j in range(k)]
    sd = [math.sqrt(sum((x[j] - mu[j]) ** 2 for x in xs) / n) or 1.0 for j in range(k)]
    zs = [[1.0] + [(x[j] - mu[j]) / sd[j] for j in range(k)] for x in xs]
    w = [0.0] * (k + 1)
    for _ in range(steps):
        g = [0.0] * (k + 1)
        for z, y in zip(zs, ys):
            e = 1 / (1 + math.exp(-sum(a * b for a, b in zip(w, z)))) - y
            for j, v in enumerate(z):
                g[j] += e * v / n
        w = [a - 0.8 * (d + (l2 * a if j else 0.0)) for j, (a, d) in enumerate(zip(w, g))]
    return lambda x: 1 / (1 + math.exp(-(w[0] + sum(w[j + 1] * (x[j] - mu[j]) / sd[j] for j in range(k))))), w


MODELS = {
    "shipped, files question": ("s_edit",),
    "shipped, depends question": ("s_depends",),
    "shipped, higher of both": ("s_max",),
    "edit alone": ("edit",),
    "file choice alone": ("choice",),
    "search alone (no model)": ("search_share", "search_top"),
    "free signals (no model)": ("search_share", "search_top", "churn", "habit"),
    "model signals": ("edit", "commit", "choice", "file_max", "file_gap"),
    "model + search": ("edit", "commit", "choice", "file_max", "file_gap", "search_share", "search_top"),
    "everything": SIGNALS,
}


def cmd_score(ns) -> None:
    answers = {r["id"]: r["scores"] for r in ev.rows(HERE / "v2_answers.jsonl")}
    data = [b for b in ev.rows(HERE / "v2.jsonl") if b["id"] in answers]
    plain = {r["id"]: r["p"] for r in ev.rows(HERE / "v2_shipped.jsonl")}
    row = {b["id"]: {"s_edit": plain[b["id"]]["edit"], "s_depends": plain[b["id"]]["depends"],
                      "s_max": max(plain[b["id"]].values()), **answers[b["id"]], **{k: b[k] for k in ("search_share", "search_top", "churn", "habit")}} for b in data}
    dev, fresh = [b for b in data if b["split"] == "dev"], [b for b in data if b["split"] == "fresh"]

    def x(b, names):
        return [lg(row[b["id"]][s]) for s in names]

    out = {"counts": {s: {"n": len(g), "need": sum(b["need"] for b in g)} for s, g in (("dev", dev), ("fresh", fresh))},
           "models": {}}
    for name, names in MODELS.items():
        held = []                                      # each dev repo judged by a fit on the others
        for repo in sorted({b["repo"] for b in dev}):
            f, _ = fit([x(b, names) for b in dev if b["repo"] != repo], [b["need"] for b in dev if b["repo"] != repo])
            held += [(f(x(b, names)), b["need"]) for b in dev if b["repo"] == repo]
        entry = {"dev_auc_held_out_repo": round(ev.auc(held), 3)}
        if ns.fresh:
            f, w = fit([x(b, names) for b in dev], [b["need"] for b in dev])
            got = [(f(x(b, names)), b["need"]) for b in fresh]
            entry |= {"fresh_auc": round(ev.auc(got), 3), "fresh_auc_95": ev.interval(got),
                      "fresh_brier": round(sum((p - y) ** 2 for p, y in got) / len(got), 3),
                      "weights": dict(zip(("bias", *names), (round(v, 2) for v in w))),
                      "at_5pct": ev.rates(got, ev.cut_for(held, 0.05)), "at_2pct": ev.rates(got, ev.cut_for(held, 0.02)),
                      "by_repo": {r: round(ev.auc([(f(x(b, names)), b["need"]) for b in fresh if b["repo"] == r]), 3)
                                  for r in sorted({b["repo"] for b in fresh})}}
        out["models"][name] = entry
        print(name, {k: v for k, v in entry.items() if k != "weights"})
    if ns.fresh:
        (HERE / "v2_results.json").write_text(json.dumps(out, indent=1) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    p = sub.add_parser("build")
    p.add_argument("repo", nargs="+", help="split:name:path:ref:count, split is dev or fresh")
    p.add_argument("--model", default="gemini-3.5-flash-lite")
    p.add_argument("--max-usd", type=float, default=0.15)
    p.set_defaults(fn=cmd_build)
    p = sub.add_parser("ask")
    p.add_argument("--limit", type=int)
    p.add_argument("--max-usd", type=float, default=0.3)
    p.set_defaults(fn=cmd_ask)
    p = sub.add_parser("shipped")
    p.add_argument("--max-usd", type=float, default=0.2)
    p.set_defaults(fn=cmd_shipped)
    p = sub.add_parser("score")
    p.add_argument("--fresh", action="store_true", help="also judge the fresh repositories: once, at the end")
    p.set_defaults(fn=cmd_score)
    ns = ap.parse_args()
    ns.fn(ns)


if __name__ == "__main__":
    main()
