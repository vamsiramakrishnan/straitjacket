"""The ctx-agy code-profile receipt replays from its committed record.

evals/agy_code_profile.py regenerates the fixture, re-grades every recorded
answer and recounts the scripts; the README's evidence paragraph cites these
numbers, so a drift between the record and the page fails here. No model.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_receipt_replays_without_a_mismatch():
    spec = importlib.util.spec_from_file_location("agy_code_profile", ROOT / "evals/agy_code_profile.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    summary, problems = module.replay()
    assert problems == []
    assert summary["finished_answers_exact"] == "10 of 10"
    assert summary["timed_out"] == ["codemode-t2-r2", "default-t2-r2"]
    receipt = " ".join((ROOT / "evals/agy-code-profile-2026-12-18.md").read_text().split())
    for claim in ("10 of 10 finished answers", "4 of 4 runs", "5 of its 31 scripts", "22 of the 31",
                  "builds 42 Python files", "14 sites", "10 variables, 4 of them", "all 110 model requests"):
        assert claim in receipt, claim


def test_live_check_replays_without_a_mismatch():
    """evals/agy-code-profile-live-2026-12-19.md: the four runs of the shipped
    launcher. The code-profile answer is re-graded against the regenerated
    fixture, and the page's numbers are checked against the record."""
    spec = importlib.util.spec_from_file_location("agy_code_profile", ROOT / "evals/agy_code_profile.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    summary, problems = module.replay_live()
    assert problems == []
    page = " ".join((ROOT / "evals/agy-code-profile-live-2026-12-19.md").read_text().split())
    for claim in ("`P=1.00 R=1.00 counts=ok`", "7 `ctx_code` scripts, 2 of them parsing with `ast` and 2 calling `ws.search`",
                  "policy `confirm-commands`", "policy `approve-commands`", "exit 2", "all 14 call sites"):
        assert claim in page, claim
    assert summary["exits"]["r4-code-unapproved"] == 2


def test_second_live_check_replays_without_a_mismatch():
    """The "Second check" section of the same page: the pull request's head,
    each run at the commit the record names. r3a is the run the --timeout
    fix was found by; r6 is a run that fix stops at 40 s."""
    spec = importlib.util.spec_from_file_location("agy_code_profile", ROOT / "evals/agy_code_profile.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _summary, problems = module.replay_live(module.LIVE_SECOND_RECORD)
    assert problems == []
    page = " ".join((ROOT / "evals/agy-code-profile-live-2026-12-19.md").read_text().split())
    second = page.split("## Second check", 1)[1]
    for claim in ("`P=1.00 R=1.00 counts=ok`", "7 `ctx_code` scripts, 3 of them parsing with `ast` and 2 calling `ws.search`",
                  "exit 124", "`timed_out` true, exit 1", "cannot be combined with --no-contain", "| 823 |", "| 41 |"):
        assert claim in second, claim
    record = module.json.loads(module.LIVE_SECOND_RECORD.read_text())
    commits = {r["name"]: r["ctx_commit"] for r in record["runs"]}
    assert commits["r3-code-t1"] == commits["r6-code-timeout-40"] == "477edfc"
    assert f"| r3 | `{commits['r3-code-t1']}` |" in second

