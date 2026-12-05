"""The Tier-0 canary set cannot shrink silently.

`pytest -m sj_canary` is the fast PR gate (CI job `canary`). A marker lives in
each file as a module-level `pytestmark`, so deleting that one line quietly
removes an invariant from the gate while every test still passes. This guard
scans the files statically (stdlib only, no subprocess) and names the file.
Growth is allowed; only a REQUIRED file losing its mark fails.
"""
from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent

REQUIRED = frozenset({
    "test_capture_and_determinism.py",
    "test_emission_gate.py",
    "test_emission_gate_fail_closed.py",
    "test_evidencebench.py",
    "test_headtail_digest.py",
    "test_hook_fail_closed.py",
    "test_hook_hot_path.py",
    "test_jobs.py",
    "test_logprofile.py",
    "test_prefix_budget.py",
    "test_pytest_census.py",
    "test_reflex.py",
    "test_secret_retrieval.py",
    "test_store_fallback.py",
})


def _is_canary_mark(n: ast.AST) -> bool:
    """``pytest.mark.sj_canary`` (optionally called); a bare string does not count."""
    if isinstance(n, ast.Call):
        n = n.func
    return (
        isinstance(n, ast.Attribute)
        and n.attr == "sj_canary"
        and isinstance(n.value, ast.Attribute)
        and n.value.attr == "mark"
    )


def _mentions_canary(node: ast.AST) -> bool:
    return any(_is_canary_mark(n) for n in ast.walk(node))


def _marked_files() -> list[str]:
    marked = []
    for path in sorted(TESTS.glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and any(
                isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets
            ) and node.value is not None and _mentions_canary(node.value):
                marked.append(path.name)
                break
    return marked


def test_required_files_keep_the_canary_mark():
    marked = set(_marked_files())
    missing = sorted(REQUIRED - marked)
    assert not missing, (
        "Tier-0 files lost `pytestmark = pytest.mark.sj_canary` (or were removed): "
        f"{missing}. Restore the mark; the set may grow but not shrink."
    )


def test_canary_set_is_not_smaller_than_the_required_floor():
    marked = _marked_files()
    assert len(marked) >= len(REQUIRED), f"only {len(marked)} files marked: {marked}"


def test_marker_is_registered_in_pyproject():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    markers = data["tool"]["pytest"]["ini_options"]["markers"]
    assert any(m.startswith("sj_canary:") for m in markers)


def test_every_file_in_the_contributing_table_exists_and_is_marked():
    text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    section = text.split("### Tier-0 canary set", 1)[1].split("\n## ", 1)[0]
    rows = "\n".join(l for l in section.splitlines() if l.startswith("|"))
    named = sorted(set(re.findall(r"`tests/(test_\w+\.py)`", rows)))
    assert named, "CONTRIBUTING.md Tier-0 canary table names no test files"
    marked = set(_marked_files())
    absent = [n for n in named if not (TESTS / n).exists()]
    unmarked = [n for n in named if n not in marked]
    assert not absent, f"CONTRIBUTING.md names test files that do not exist: {absent}"
    assert not unmarked, f"CONTRIBUTING.md names files without the sj_canary mark: {unmarked}"
    assert set(named) == REQUIRED, "CONTRIBUTING.md table and REQUIRED set disagree"


def test_contributing_table_has_one_row_per_required_file():
    text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    section = text.split("### Tier-0 canary set", 1)[1].split("\n## ", 1)[0]
    rows = [l for l in section.splitlines() if l.startswith("|") and "`tests/" in l]
    named = [m for l in rows for m in re.findall(r"`tests/(test_\w+\.py)`", l)]
    assert len(named) == len(set(named)) == len(REQUIRED), (
        f"CONTRIBUTING.md table lists {len(named)} files ({len(set(named))} distinct); "
        f"REQUIRED has {len(REQUIRED)}"
    )


def test_benchmark_md_describes_the_real_canary_set():
    """evals/BENCHMARK.md must not promise coverage the marked set lacks."""
    text = (ROOT / "evals" / "BENCHMARK.md").read_text(encoding="utf-8")
    labels = re.findall(r"sj-canary-(\d+)", text)
    assert labels, "evals/BENCHMARK.md no longer labels the smoke/ canary set"
    assert {int(n) for n in labels} == {len(REQUIRED)}, (
        f"evals/BENCHMARK.md labels the canary set {labels}; REQUIRED has {len(REQUIRED)} files"
    )
    row = next(l for l in text.splitlines() if l.startswith("| 0 · PR canary"))
    disclaimed = "NOT in the set" in row
    for word, stem in {"store": "store", "jobs": "jobs", "secrets": "secret"}.items():
        in_set = any(stem in name for name in REQUIRED)
        claimed = bool(re.search(rf"\b{word}\b", row)) and not disclaimed
        assert in_set or not claimed, (
            f"BENCHMARK.md Tier-0 row claims {word} coverage but no REQUIRED file covers it"
        )
