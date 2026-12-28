"""Does the short digest layout cost answers? Same tasks, both layouts.

    python evals/digest_layout_eval.py tokens
    GEMINI_API_KEY=… python evals/digest_layout_eval.py agent MODEL REPS

``agent`` gives a model one digest and one question, and lets it run up to four
``ctx get`` / ``ctx search`` calls before it answers. ``diagnose`` tasks are the
logs in tests/fixtures/evidence_logs; ``fetch`` tasks need a line the digest
does not show. Answers are checked by substring, never by a model.
"""
from __future__ import annotations

import collections
import concurrent.futures as cf
import json
import os
import random
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "evidence_logs"
LAYOUTS = ("full", "compact")
STEPS = 4

#: Every inner tuple must have one member in the answer.
DIAGNOSE = {
    "build_cmake.log": [("font_table_load",)],
    "pytest_run.log": [("test_invoice_total_rounding",), ("10.01", "round")],
    "server.log": [("EMFILE", "too many open files")],
    "worker_traces.log": [("no space left", "disk full", "ENOSPC", "out of space", "out of disk")],
    "service.jsonl": [("signing key",)],
    "webpack_build.log": [("PaymentSummary",), ("checkout",)],
    "migration.log": [("0042",), ("dup@example.com",)],
    "k8s_events.log": [("OOM",)],
    "nightly_verify.log": [("17",), ("checksum",)],
    "integration_junit.log": [("uploadLargeFile",), ("timeout", "no response", "30000")],
}


def tasks(logs: Path) -> list[tuple[str, str, str, list[tuple[str, ...]]]]:
    """(kind, file, question, key), with every file written under ``logs``."""
    index = {i["file"]: i["question"] for i in json.loads((FIXTURES / "index.json").read_text())["items"]}
    out = []
    for name, key in DIAGNOSE.items():
        shutil.copy(FIXTURES / name, logs / name)
        out.append(("diagnose", name, index[name], key))
    rng = random.Random(5)
    v = [rng.randrange(10**5, 10**6) for _ in range(3000)]

    def add(name: str, text: str, question: str, *answers: str) -> None:
        (logs / name).write_text(text)
        out.append(("fetch", name, question, [(a,) for a in answers]))

    add("workers.log", "".join(f"10:{i // 60 % 60:02}:{i % 60:02} worker-{i} finished, checksum {v[i]}\n"
                               for i in range(3000)), "Which checksum did worker-1733 report?", str(v[1733]))
    add("inv.csv", "sku,qty,price\n" + "".join(f"SKU{i:05},{v[i] % 997},{v[i] / 100:.2f}\n" for i in range(2500)),
        "What is the price of SKU01444?", f"{v[1444] / 100:.2f}")
    add("cfg.json", json.dumps({"services": [{"name": f"svc{i}", "port": v[i] % 60000, "owner": f"team{v[i] % 41}"}
                                             for i in range(900)]}, indent=1),
        "Which port does svc611 use?", str(v[611] % 60000))
    add("blame.txt", "".join(f"{v[i]:07x} (dev{v[i] % 9}) line {i} of the module\n" for i in range(2800)),
        "What exactly is on line 2210 of the output? Quote it.", "line 2209 of the module", f"{v[2209]:07x}")
    add("errs.log", "".join(f"{'ERROR' if i % 23 == 0 else 'INFO'} job {i} code={v[i]}\n" for i in range(3000)),
        "What code did the last ERROR line report?", str(v[2990]))
    add("notes.md", "".join(f"## Step {i}\n\nSet the limit to {v[i]}.\n\n" for i in range(400)),
        "Which limit does step 287 set?", str(v[287]))
    return out


def ctx(base: Path, layout: str, args: list[str]) -> str:
    p = subprocess.run([sys.executable, "-m", "ctx", *args], cwd=base / layout, capture_output=True, text=True,
                       timeout=60, check=False,
                       env={**os.environ, "CTX_STATE_HOME": str(base / f"state-{layout}"),
                            "CTX_DIGEST_LAYOUT": layout, "PYTHONPATH": str(ROOT / "src")})
    return (p.stdout or p.stderr)[:6000]


def ask(model: str, turns: list[dict]) -> tuple[str, int]:
    body = {"contents": turns, "generationConfig": {"temperature": 0.7, "responseMimeType": "application/json"}}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    for wait in (1, 3, 5, 0):
        try:
            req = urllib.request.Request(url, json.dumps(body).encode(), {
                "content-type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]})
            doc = json.load(urllib.request.urlopen(req, timeout=40))
            text = "".join(p.get("text", "") for p in doc["candidates"][0]["content"]["parts"])
            return text, doc["usageMetadata"]["promptTokenCount"]
        except (OSError, KeyError, ValueError):
            time.sleep(wait)
    raise RuntimeError("the model API did not answer")


def solve(base: Path, model: str, layout: str, digest: str, question: str, key: list[tuple[str, ...]]):
    prompt = (f"You ran a command. This digest of its output is all you see:\n\n{digest}\nQuestion: {question}\n\n"
              'Reply with JSON: {"run": "ctx get ..."} or {"run": "ctx search run:ID \'regex\'"} to read more of the '
              'saved output, or {"answer": "..."} with the specific cause (names, values) once you know it.')
    turns = [{"role": "user", "parts": [{"text": prompt}]}]
    tokens = calls = 0
    while True:
        text, used = ask(model, turns)
        tokens += used
        try:
            reply = json.loads(text)
            reply = reply[0] if isinstance(reply, list) else reply
        except (ValueError, IndexError):
            reply = {"answer": text}
        if "run" not in reply or calls == STEPS:
            answer = str(reply.get("answer", "")).lower()
            return all(any(k.lower() in answer for k in group) for group in key), tokens, calls
        calls += 1
        try:
            args = shlex.split(str(reply["run"]))[1:]
        except ValueError:
            args = []
        out = ctx(base, layout, args) if args and args[0] in ("get", "search", "stats") else "only ctx get / ctx search"
        turns += [{"role": "model", "parts": [{"text": text}]},
                  {"role": "user", "parts": [{"text": out + "\nReply with JSON as before."}]}]


def main(argv: list[str]) -> int:
    with tempfile.TemporaryDirectory(prefix="ctx-layout-") as td:
        base = Path(td)
        for layout in LAYOUTS:
            (base / layout / "logs").mkdir(parents=True)
            (base / layout / "ctx.toml").write_text("version = 1\n")
            todo = tasks(base / layout / "logs")
        first = {(t[1], a): ctx(base, a, ["run", "--", "cat", f"logs/{t[1]}"]) for t in todo for a in LAYOUTS}
        if argv[:1] == ["tokens"]:
            import tiktoken

            enc = tiktoken.get_encoding("o200k_base")
            total = {a: sum(len(enc.encode(d)) for (_, x), d in first.items() if x == a) for a in LAYOUTS}
            print(json.dumps({**total, "saved": f"{1 - total['compact'] / total['full']:.0%}"}))
            return 0
        model, reps = argv[1], int(argv[2])
        sums = collections.defaultdict(lambda: [0, 0, 0, 0])
        with cf.ThreadPoolExecutor(16) as pool:
            jobs = [(t, a, pool.submit(solve, base, model, a, first[t[1], a], t[2], t[3]))
                    for t in todo for a in LAYOUTS for _ in range(reps)]
            for t, a, job in jobs:
                right, tokens, calls = job.result()
                row = sums[t[0], a]
                row[0] += right
                row[1] += 1
                row[2] += tokens
                row[3] += calls
        for (kind, a), (right, n, tokens, calls) in sorted(sums.items()):
            print(f"{model} {kind:9} {a:8} right {right}/{n}  input tokens {tokens:,}  fetches {calls}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
