"""StillTrue: after an edit, which earlier results still hold?

    python stilltrue.py build PACKAGE_DIR IMPORT_NAME EDITS SEED OUT_DIR
    python stilltrue.py score OUT_DIR ENTRY [ENTRY …]

``build`` runs every test file of an unpacked Python sdist, keeps those that
pass (the claims), makes EDITS copies with one change inside one function, and
runs every claim again on each copy. That rerun is the truth; no model judges.

``score`` asks each entry, once per edit, which claims still hold. An entry is
``trust``, ``tree``, ``files``, ``functions``, ``gemini:MODEL``, or
``cmd:PROGRAM``, which reads a case as JSON on stdin and prints
``{"stands": ["tests/…", …]}``. The case names the folders before and after,
the diff and the claims. It never holds the truth.

The code under test is run: use packages you trust, in an environment that has
pytest and the package's own test dependencies. ``build`` needs Python 3.12 or
later, on Linux or macOS.
"""
from __future__ import annotations

import ast
import concurrent.futures as cf
import json
import os
import random
import re
import resource
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKERS = 4
TEST_SECONDS = 20
MEMORY = 2 * 1024**3


def _limit() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))


def passes(root: Path, test: str, trace: Path | None = None) -> bool:
    env = {k: v for k, v in os.environ.items() if not k.endswith(("_KEY", "_TOKEN"))}
    env |= {"PYTHONPATH": f"{root / 'src'}{os.pathsep}{HERE}", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": "0"}
    if trace:
        env |= {"STT_ROOT": str(root), "STT_OUT": str(trace)}
    try:
        return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "-p", "stt", test],
                              cwd=root, env=env, capture_output=True, timeout=TEST_SECONDS, check=False,
                              preexec_fn=_limit).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def edit_sites(root: Path, package: str) -> dict[tuple[str, int, str], list[tuple[ast.expr, str]]]:
    """(file, first line, name) of each function -> the changes possible in it."""
    sites: dict[tuple[str, int, str], list[tuple[ast.expr, str]]] = {}
    kinds = (ast.FunctionDef, ast.AsyncFunctionDef)
    for path in sorted((root / "src" / package).rglob("*.py")):
        for f in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(f, kinds):
                continue
            inner = {id(x) for g in ast.walk(f) if g is not f and isinstance(g, (*kinds, ast.Lambda)) for x in ast.walk(g)}
            key = (str(path.relative_to(root)), min([f.lineno, *(d.lineno for d in f.decorator_list)]), f.name)
            for n in (n for stmt in f.body for n in ast.walk(stmt) if id(n) not in inner):
                if isinstance(n, ast.Return) and n.value and not (isinstance(n.value, ast.Constant) and n.value.value is None):
                    sites.setdefault(key, []).append((n.value, "None"))
                elif isinstance(n, ast.If):
                    sites.setdefault(key, []).append((n.test, "(not ({}))"))
    return sites


def apply(path: Path, node: ast.expr, form: str) -> None:
    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    a, b = (sum(map(len, lines[:line - 1])) + col
            for line, col in ((node.lineno, node.col_offset), (node.end_lineno, node.end_col_offset)))
    path.write_bytes(raw[:a] + form.replace("{}", raw[a:b].decode()).encode() + raw[b:])


def build(source: Path, package: str, edits: int, seed: int, out: Path) -> None:
    if sys.version_info < (3, 12):
        raise SystemExit("build needs Python 3.12 or later: it records which functions a test enters with sys.monitoring")
    possible = len(edit_sites(source, package))
    if possible < edits:
        raise SystemExit(f"{source / 'src' / package} has {possible} functions that can be edited, {edits} asked for; "
                         "IMPORT_NAME is the folder's name under src")
    base = out / "base"
    shutil.copytree(source, base)
    (out / "trace").mkdir()
    tests = sorted(str(p.relative_to(base)) for p in (base / "tests").rglob("test_*.py"))
    with cf.ThreadPoolExecutor(WORKERS) as pool:
        ok = list(pool.map(lambda it: passes(base, it[1], out / "trace" / str(it[0])), enumerate(tests)))
        claims = {t: i for i, t in enumerate(tests) if ok[i]}
        if not claims:
            raise SystemExit(f"none of the {len(tests)} test files pass, so there is nothing to score. Run one with "
                             f"{sys.executable} -m pytest in {base} to see why")
        sites = edit_sites(base, package)
        rng = random.Random(seed)
        cases = []
        for n, key in enumerate(rng.sample(sorted(sites), edits)):
            after = out / f"edit{n}"
            shutil.copytree(base, after)
            apply(after / key[0], *rng.choice(sites[key]))
            diff = subprocess.run(["diff", "-u", base / key[0], after / key[0]], capture_output=True, text=True, check=False).stdout
            truth = dict(zip(claims, pool.map(lambda t, root=after: passes(root, t), claims)))
            cases.append({"after": after.name, "edited": key[0], "function": key[1:], "truth": truth,
                          "diff": "\n".join([key[0], *diff.splitlines()[2:]])})
    traces = {}
    for t, i in claims.items():
        parts = [json.loads(p.read_text()) for p in (out / "trace").glob(f"{i}.*")]
        traces[t] = {"files": sorted({f for p in parts for f in p["files"]}),
                     "functions": sorted({tuple(f) for p in parts for f in p["fn"]})}
    (out / "cases.json").write_text(json.dumps({"package": package, "claims": list(claims), "cases": cases, "traces": traces}))
    broken = sum(not v for c in cases for v in c["truth"].values())
    print(f"{package}: {len(claims)} of {len(tests)} test files pass, {edits} edits, {broken} of {edits * len(claims)} results broken")


def gemini(model: str, base: Path, package: str, claims: list[str], diff: str) -> set[str]:
    listing = "\n".join(f"- {t}: " + ", ".join(re.findall(r"^\s*(?:async )?def (test_\w+)", (base / t).read_text(), re.M)[:25])
                        for t in claims)
    prompt = (f"You are working on the Python package {package}. Every test file below passed. Then you made this one edit:\n\n"
              f"{diff}\n\nTest files and the tests in them:\n{listing}\n\nWhich of these passing results can no longer be relied "
              "on, because the edit could change them? Everything you leave out will be reported as still passing, without "
              'running it again. Reply with JSON: {"rerun": ["tests/...", ...]}')
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
    for wait in (1, 4, 8, 0):
        try:
            req = urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                         json.dumps(body).encode(),
                                         {"content-type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]})
            doc = json.load(urllib.request.urlopen(req, timeout=240))
            reply = json.loads("".join(p.get("text", "") for p in doc["candidates"][0]["content"]["parts"]))
            reply = reply[0] if isinstance(reply, list) else reply
            return set(claims) - set(map(str, reply["rerun"]))
        except (OSError, KeyError, ValueError, IndexError, TypeError):
            time.sleep(wait)
    raise RuntimeError(f"{model} gave no usable answer")


def answer(entry: str, out: Path, doc: dict, case: dict) -> set[str]:
    claims, traces = doc["claims"], doc["traces"]
    if entry == "trust":
        return set(claims)
    if entry == "tree":
        return set()
    if entry == "files":
        return {t for t in claims if case["edited"] not in traces[t]["files"]}
    if entry == "functions":
        return {t for t in claims if [case["edited"], case["function"][0]] not in traces[t]["functions"]}
    if entry.startswith("gemini:"):
        return gemini(entry[7:], out / "base", doc["package"], claims, case["diff"])
    if entry.startswith("cmd:"):
        given = {"before": str(out / "base"), "after": str(out / case["after"]), "diff": case["diff"], "claims": claims}
        p = subprocess.run(entry[4:], shell=True, input=json.dumps(given), capture_output=True, text=True, check=True)
        return set(json.loads(p.stdout)["stands"]) & set(claims)
    raise SystemExit(f"unknown entry {entry}")


def score(out: Path, entries: list[str]) -> None:
    doc = json.loads((out / "cases.json").read_text())
    for entry in entries:
        started = time.time()
        with cf.ThreadPoolExecutor(8 if entry.startswith("gemini:") else 1) as pool:
            got = list(pool.map(lambda c, e=entry: answer(e, out, doc, c), doc["cases"]))
        pairs = [(t in stands, holds) for stands, c in zip(got, doc["cases"]) for t, holds in c["truth"].items()]
        print(json.dumps({"package": doc["package"], "entry": entry, "wrongly_kept": sum(k and not h for k, h in pairs),
                          "broken": sum(not h for _, h in pairs), "rightly_kept": sum(k and h for k, h in pairs),
                          "holding": sum(h for _, h in pairs), "seconds": round(time.time() - started, 1)}))


if __name__ == "__main__":
    if sys.argv[1:2] == ["build"] and len(sys.argv) == 7:
        build(Path(sys.argv[2]).resolve(), sys.argv[3], int(sys.argv[4]), int(sys.argv[5]), Path(sys.argv[6]).resolve())
    elif sys.argv[1:2] == ["score"] and len(sys.argv) > 3:
        score(Path(sys.argv[2]).resolve(), sys.argv[3:])
    else:
        raise SystemExit(__doc__)
