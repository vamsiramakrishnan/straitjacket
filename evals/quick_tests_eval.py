#!/usr/bin/env python3
"""What does ``[tests] quick`` save on a real suite, and what does it miss?

Plants one small fault at a time in random functions, then runs the suite through
``ctx run``: once whole, and once as the quick steps go (fault, repair, same
command again). Results are in quick-tests-2026-12-30.md. Example:

    python evals/quick_tests_eval.py networkx-3.5 --source networkx --tests networkx \\
        --python venv/bin/python --edits 4 --seed 11 --out out/nx

``--python`` is the interpreter that has pytest, pytest-testmon and what the
project needs. The project is copied; the original is not touched.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import random
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

QUICK, PLAIN = "version = 1\n[tests]\nquick = true\n", "version = 1\n"


def sites(root: Path, source: str) -> list[tuple[Path, str, ast.expr, str]]:
    """Every place a fault can go: a return value lost, or a condition turned round."""
    out = []
    for path in sorted((root / source).rglob("*.py")):
        if "tests" in path.relative_to(root).parts or path.name.startswith("test_"):
            continue
        for f in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for n in ast.walk(f):
                    if isinstance(n, ast.Return) and n.value and not isinstance(n.value, ast.Constant):
                        out.append((path, f.name, n.value, "None"))
                    elif isinstance(n, ast.If):
                        out.append((path, f.name, n.test, "(not ({}))"))
    return out


def plant(path: Path, node: ast.expr, form: str) -> None:
    raw = path.read_bytes()
    lines = raw.splitlines(keepends=True)
    a, b = (sum(map(len, lines[:line - 1])) + col
            for line, col in ((node.lineno, node.col_offset), (node.end_lineno, node.end_col_offset)))
    path.write_bytes(raw[:a] + form.replace("{}", raw[a:b].decode()).encode() + raw[b:])


def run(ws: Path, out: Path, python: str, tests: str, config: str) -> dict:
    if (ws / "ctx.toml").read_text() != config:
        (ws / "ctx.toml").write_text(config)
    env = {k: v for k, v in os.environ.items() if not k.endswith(("_KEY", "_TOKEN"))}
    env |= {"CTX_STATE_HOME": str(out / "state"), "PYTHONDONTWRITEBYTECODE": "1"}
    command = (f"{shlex.quote(python)} -m pytest -q --tb=no -rfE -p no:cacheprovider "
               f"--basetemp={shlex.quote(str(out / 'tmp'))} {tests} > {shlex.quote(str(out / 'out.txt'))} 2>&1")
    t = time.time()
    subprocess.run([sys.executable, "-m", "ctx", "run", "--passthrough", "--shell", "--", command],
                   cwd=ws, env=env, capture_output=True, check=False)
    seconds, text = round(time.time() - t, 1), (out / "out.txt").read_text(errors="replace")
    return {"seconds": seconds,
            "failed": sorted({x.split(" - ")[0].split(" ", 1)[1] for x in text.splitlines()
                              if x.startswith(("FAILED ", "ERROR "))}),
            "said": next((x for x in reversed(text.splitlines()) if x.startswith("ctx quick tests")), "")}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("project", type=Path)
    p.add_argument("--source", required=True, help="folder to plant faults in, relative to the project")
    p.add_argument("--tests", default="", help="arguments for pytest")
    p.add_argument("--python", default=sys.executable)
    p.add_argument("--edits", type=int, default=4)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    out = a.out.resolve()
    ws = out / "ws"
    python = os.path.abspath(a.python)  # not resolve(): a venv's python is a link
    shutil.copytree(a.project, ws, symlinks=True, ignore=shutil.ignore_patterns("__pycache__", ".git"))
    (ws / "ctx.toml").write_text(PLAIN)

    def go(config: str) -> dict:
        return run(ws, out, python, a.tests, config)

    places = sites(ws, a.source)
    if len(places) < a.edits:
        raise SystemExit(f"{len(places)} places for a fault under {a.source}, {a.edits} asked for")
    whole = go(PLAIN)
    printed = (out / "out.txt").read_text(errors="replace")
    if " passed" not in printed:
        raise SystemExit(f"the suite did not run:\n{printed[-1500:]}")
    first = go(QUICK)
    if "pytest-testmon is not installed" in first["said"]:
        raise SystemExit(f"{python} has no pytest-testmon")
    before = set(whole["failed"])
    print(f"whole suite {whole['seconds']} s · first, recording run {first['seconds']} s", flush=True)
    total: dict[str, float] = {}
    for path, name, node, form in random.Random(a.seed).sample(places, a.edits):
        old = path.read_bytes()
        plant(path, node, form)
        try:
            r = {"quick_fault": go(QUICK), "whole_fault": go(PLAIN)}
        finally:
            path.write_bytes(old)
        r |= {"quick_repair": go(QUICK), "quick_whole": go(QUICK)}
        broken = set(r["whole_fault"]["failed"]) - before
        missed = broken - set(r["quick_fault"]["failed"])
        for k, v in r.items():
            total[k] = total.get(k, 0) + v["seconds"]
        with open(out / "log.jsonl", "a", encoding="utf-8") as h:
            h.write(json.dumps({"file": str(path.relative_to(ws)), "function": name, **r}) + "\n")
        print(f"{path.relative_to(ws)} {name}: broke {len(broken)}, missed {len(missed)} · "
              + " · ".join(f"{k} {v['seconds']} s" for k, v in r.items()), flush=True)
    print("total:", {k: round(v) for k, v in total.items()})


if __name__ == "__main__":
    main()
