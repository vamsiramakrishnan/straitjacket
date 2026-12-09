from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from conftest import make_ws
from ctx.digest import picker as picker_mod
from ctx.read_delta import SessionReadLedger


class _SlowGateScorer:
    def __init__(self, scores: list[float]) -> None:
        self._scores = scores
        self.started = threading.Event()
        self.release = threading.Event()

    def score(self, intent: str, command: str, candidates: list[str]):
        self.started.set()
        self.release.wait(timeout=2.0)
        return self._scores[: len(candidates)], 42


def test_pre_edit_baseline_enforces_overall_deadline(tmp_path, monkeypatch):
    from ctx import edit_delta, hook

    ws = make_ws(tmp_path)
    for name in ("a.py", "b.py", "c.py", "d.py"):
        (ws.root / name).write_text("x = 1\n", encoding="utf-8")

    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    seen_timeouts: list[tuple[str, float]] = []

    def fake_capture(root, path, *, session_id, store, ws, lsp_timeout, old_text=None, new_text=None):
        seen_timeouts.append((path, lsp_timeout))
        now[0] += 0.35

    monkeypatch.setattr(edit_delta, "capture_pre_edit", fake_capture)

    patch_text = "\n".join(
        f"*** Update File: {ws.root / name}" for name in ("a.py", "b.py", "c.py", "d.py")
    )
    payload = {
        "session_id": "s-pre",
        "cwd": str(ws.root),
        "tool_name": "Edit",
        "tool_input": {"patch": patch_text},
    }
    policy = {"post_edit_diagnostics": True, "read_diff_dedup": True}
    hook._capture_pre_edit_baselines(payload, str(ws.root), policy)
    assert [t for _, t in seen_timeouts] == [0.25, 0.25, 0.0, 0.0]


def test_post_edit_delta_stops_lsp_after_deadline_and_keeps_ledger(
    tmp_path, monkeypatch, state_home
):
    from ctx import edit_delta, hook

    ws = make_ws(tmp_path)
    (ws.root / "a.py").write_text("a = 1\n", encoding="utf-8")
    (ws.root / "b.py").write_text("b = 2\n", encoding="utf-8")
    (ws.root / "c.py").write_text("c = 3\n", encoding="utf-8")

    now = [200.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    calls: list[tuple[str, float]] = []

    def fake_consume(
        root,
        rel,
        *,
        session_id,
        store,
        ws,
        changed_paths,
        lsp_timeout,
        warm_only,
        warm_background,
        update_read_ledger,
    ):
        calls.append((rel, lsp_timeout))
        now[0] += 1.18
        return SimpleNamespace(additional_context=f"diag:{rel}")

    monkeypatch.setattr(edit_delta, "consume_post_edit", fake_consume)
    policy = {"post_edit_diagnostics": True, "read_diff_dedup": True}
    monkeypatch.setattr(hook, "_load_guard_policy", lambda _root: policy)

    patch_text = "\n".join(
        f"*** Update File: {ws.root / name}" for name in ("a.py", "b.py", "c.py")
    )
    payload = {
        "session_id": "s-post",
        "cwd": str(ws.root),
        "tool_name": "Edit",
        "tool_input": {"patch": patch_text},
    }
    out = hook._post_edit_delta_context(payload, "claude-code")
    assert out is not None
    assert len(calls) == 1
    assert calls[0][0] == "a.py"
    assert abs(calls[0][1] - 0.5) < 1e-6

    ledger = SessionReadLedger(ws.root, session_id="s-post", ws=ws)
    assert ledger.get_entry("b.py") is not None
    assert ledger.get_entry("c.py") is not None


def test_shadow_picker_choose_nonblocking_and_writes_ledger_after_finish(tmp_path):
    ws = make_ws(tmp_path)
    scorer = _SlowGateScorer([0.2, 0.9, 0.1])
    policy = SimpleNamespace(
        mode="shadow",
        model="fake-model",
        threshold=0.5,
        max_candidates=10,
        max_candidate_bytes=600,
    )
    stream_lines = ["E: first error", "E: root cause here", "E: trailing noise"]
    emap = SimpleNamespace(
        first_line=1,
        stream="stdout",
        lines={"stdout": stream_lines},
        pem={},
        messages=[
            SimpleNamespace(stream="stdout", first=1, last=1, count=1),
            SimpleNamespace(stream="stdout", first=2, last=2, count=1),
            SimpleNamespace(stream="stdout", first=3, last=3, count=1),
        ],
    )
    # Build minimal stream lookup expected by picker.candidates
    stream_view = SimpleNamespace(
        name="stdout",
        lines=3,
        text_lines=stream_lines,
    )
    emap.ctx = SimpleNamespace(stream=lambda _s: stream_view)

    run = picker_mod.PickerRun(policy, ws.root, "pytest -q", None, scorer=scorer)
    t0 = time.perf_counter()
    order, labels = run.choose(emap, 2)
    run.finish("run:shadow1#stdout")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert (order, labels) == (None, None)
    assert elapsed_ms < 200.0
    assert scorer.started.wait(timeout=1.0)
    scorer.release.set()

    rows = picker_mod.read_ledger(ws.root)
    assert len(rows) == 1
    row = rows[0]
    assert row["handle"] == "run:shadow1#stdout"
    assert row["scores"] == [0.2, 0.9, 0.1]
    assert row["model_order"] == ["stdout:L2", "stdout:L1", "stdout:L3"]
    assert row["expanded"] == ["stdout:L1", "stdout:L2"]


def test_shadow_picker_rerank_units_nonblocking(tmp_path):
    ws = make_ws(tmp_path)
    scorer = _SlowGateScorer([0.1, 0.95, 0.4])
    policy = SimpleNamespace(
        mode="shadow",
        model="fake-model",
        threshold=0.5,
        max_candidates=10,
        max_candidate_bytes=600,
    )
    cands = [
        picker_mod.UnitCandidate("u1", "u1", "first", 10.0),
        picker_mod.UnitCandidate("u2", "u2", "second", 10.0),
        picker_mod.UnitCandidate("u3", "u3", "third", 9.8),
    ]
    run = picker_mod.PickerRun(policy, ws.root, "rg foo .", "needle", scorer=scorer)
    t0 = time.perf_counter()
    picked = run.rerank_units(cands, top_k=2, question="Which unit?")
    run.finish("run:shadow2#stdout")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert [c.unit_id for c in picked] == ["u1", "u2"]
    assert elapsed_ms < 200.0
    assert scorer.started.wait(timeout=1.0)
    scorer.release.set()

    rows = picker_mod.read_ledger(ws.root)
    assert len(rows) == 1
    row = rows[0]
    assert row["handle"] == "run:shadow2#stdout"
    assert row["model_order"] == ["u2", "u3", "u1"]
    assert row["expanded"] == ["u1", "u2"]


def test_shadow_picker_concurrency_cap_does_not_block(tmp_path):
    ws = make_ws(tmp_path)
    scorer = _SlowGateScorer([0.1, 0.9, 0.4])
    policy = SimpleNamespace(
        mode="shadow",
        model="fake-model",
        threshold=0.5,
        max_candidates=10,
        max_candidate_bytes=600,
    )
    cands = [
        picker_mod.UnitCandidate("u1", "u1", "first", 10.0),
        picker_mod.UnitCandidate("u2", "u2", "second", 10.0),
        picker_mod.UnitCandidate("u3", "u3", "third", 9.8),
    ]

    for i in range(picker_mod._MAX_CONCURRENT_SHADOW + 3):
        run = picker_mod.PickerRun(policy, ws.root, "rg foo .", "needle", scorer=scorer)
        run.rerank_units(cands, top_k=2)
        run.finish(f"run:cap{i}#stdout")

    with picker_mod._SHADOW_LOCK:
        active = len([t for t in picker_mod._SHADOW_THREADS if t.is_alive()])
    assert active <= picker_mod._MAX_CONCURRENT_SHADOW

    scorer.release.set()
    rows = picker_mod.read_ledger(ws.root)
    assert len(rows) == picker_mod._MAX_CONCURRENT_SHADOW + 3
    busy = [r for r in rows if r.get("error") == "shadow_busy"]
    assert len(busy) == 3
