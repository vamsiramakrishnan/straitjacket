"""The session-switch eval's own arithmetic and labels (no network)."""

from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "evals" / "session_switch"
spec = importlib.util.spec_from_file_location("session_switch_eval", HERE / "session_switch.py")
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)


def _c(sha, subject, *files):
    return {"sha": sha, "subject": subject, "files": list(files), "code": list(files)}


def test_a_boundary_is_labelled_by_the_files_the_next_commit_shares():
    log = [_c("a", "one", "x.py"), _c("b", "two", "y.py"), _c("c", "three", "z.py"),
           _c("d", "again", "x.py", "n.py"), _c("e", "other", "q.py")]
    first, second = ev.boundaries("r", "dev", log)
    assert (first["need"], first["shared"], first["files"]) == (1, 1, ["z.py", "y.py", "x.py"])
    assert second["need"] == 0 and second["prev"] == ["two", "three", "again"]


def test_auc_counts_ties_as_half():
    assert ev.auc([(0.9, 1), (0.1, 0)]) == 1.0
    assert ev.auc([(0.1, 1), (0.9, 0)]) == 0.0
    assert ev.auc([(0.5, 1), (0.5, 0), (0.9, 1), (0.1, 0)]) == 0.875
    assert math.isnan(ev.auc([(0.5, 1)]))


def test_the_cut_never_drops_more_needed_sessions_than_allowed():
    pairs = [(i / 20, 1) for i in range(20)] + [(0.0, 0), (0.02, 0), (0.5, 0)]
    cut = ev.cut_for(pairs, 0.05)
    assert ev.rates(pairs, cut) == {"wrong_new": 1, "needed": 20, "right_new": 2, "free": 3}


def test_the_new_request_is_last_in_what_the_model_sees():
    b = {"prev": ["p1", "p2"], "files": ["f.py"], "new": "ignored"}
    assert ev.context(b, "do it").endswith("new request:\ndo it")


def test_assumed_savings_follow_the_break_even_formula():
    # 10 * (100K - 20K) - 25 * 20K, over two boundaries of which one switches
    assert ev.tokens_saved([(True, {"shared": 0}), (False, {"shared": 0})], 100_000, 10) == 150_000


def test_the_recorded_results_reproduce_from_the_recorded_answers(tmp_path, monkeypatch, capsys):
    for name in ("boundaries.jsonl", "answers.jsonl"):
        (tmp_path / name).write_bytes((HERE / name).read_bytes())
    monkeypatch.setattr(ev, "HERE", tmp_path)
    monkeypatch.setattr(ev, "interval", lambda *a, **k: None)   # the bootstrap is slow, and seeded
    ev.cmd_score(type("NS", (), {"max_wrong": 0.05}))
    capsys.readouterr()

    def strip(node):
        return {k: strip(v) for k, v in node.items() if not k.endswith("_95")} if isinstance(node, dict) else node

    want = json.loads((HERE / "results.json").read_text())
    assert strip(json.loads((tmp_path / "results.json").read_text())) == strip(want)


def _load(name):
    import sys
    sys.path.insert(0, str(HERE))
    try:
        spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(HERE))


def test_round_two_reproduces_from_the_recorded_answers(tmp_path, monkeypatch, capsys):
    contrast = _load("contrast")
    for name in ("v2.jsonl", "v2_answers.jsonl", "v2_shipped.jsonl"):
        (tmp_path / name).write_bytes((HERE / name).read_bytes())
    monkeypatch.setattr(contrast, "HERE", tmp_path)
    monkeypatch.setattr(contrast.ev, "interval", lambda *a, **k: None)
    keep = "shipped, files question"
    monkeypatch.setattr(contrast, "MODELS", {keep: contrast.MODELS[keep]})
    contrast.cmd_score(type("NS", (), {"fresh": True}))
    capsys.readouterr()
    got = json.loads((tmp_path / "v2_results.json").read_text())["models"][keep]
    want = json.loads((HERE / "v2_results.json").read_text())["models"][keep]
    assert {k: v for k, v in got.items() if k != "fresh_auc_95"} == {k: v for k, v in want.items() if k != "fresh_auc_95"}


def test_the_agent_scenarios_can_be_solved_and_are_not_solved_at_the_start(tmp_path):
    live = _load("live")
    solve = {
        "stock": ("kit/top.py", "TOP = ['eyelet', 'nut', 'dowel']"),
        "rule_cents": ("kit/bill.py", "def split_bill(t, n):\n    return [t // n + (i < t % n) for i in range(n)]"),
        "retry": ("kit/retry.py", "def delays():\n    return [0.5, 1, 2, 3]"),
    }
    counts = {n: (i * 733 + 211) % 997 for i, n in enumerate(
        "bolt cog dowel eyelet flange gasket hinge insert joint keyway lever magnet nut oring pin".split())}
    solve["stock"] = ("kit/top.py", f"TOP = {sorted(counts, key=counts.get, reverse=True)[:3]}")
    for sc in live.SCENARIOS:
        root = tmp_path / sc["id"]
        root.mkdir()
        ws = live.workspace(root, sc)
        assert not live.grade(ws, sc), sc["id"]
        if sc["id"] in solve:
            name, body = solve[sc["id"]]
            (ws / name).write_text(body + "\n")
            assert live.grade(ws, sc), sc["id"]


def test_agent_results_reproduce_from_the_recorded_runs(tmp_path, monkeypatch, capsys):
    live = _load("live")
    (tmp_path / "live_runs.jsonl").write_bytes((HERE / "live_runs.jsonl").read_bytes())
    monkeypatch.setattr(live, "HERE", tmp_path)
    live.cmd_score(None)
    capsys.readouterr()
    assert json.loads((tmp_path / "live_results.json").read_text()) == json.loads((HERE / "live_results.json").read_text())


def test_long_session_results_reproduce_and_no_need_was_met_early(tmp_path, monkeypatch, capsys):
    import sys
    monkeypatch.syspath_prepend(str(HERE))
    long = _load("long")
    (tmp_path / "long_runs.jsonl").write_bytes((HERE / "long_runs.jsonl").read_bytes())
    monkeypatch.setattr(long, "HERE", tmp_path)
    long.cmd_score(None)
    capsys.readouterr()
    got = json.loads((tmp_path / "long_results.json").read_text())
    assert got == json.loads((HERE / "long_results.json").read_text()) and got["left_out"] == []
    for name in ("live", "session_switch"):
        sys.modules.pop(name, None)


def test_every_long_session_plants_every_need_and_changes_come_after():
    long = _load("long")
    for s in range(3):
        marks = [m for _, m in long.requests(s)]
        assert len(marks) == 26 and {n["id"] for n in long.NEEDS} <= set(marks)
        assert all(marks.index(m) > marks.index(m[:-1]) for m in marks if m and m.endswith("+"))
