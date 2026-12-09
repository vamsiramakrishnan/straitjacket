"""Tests for generalized ambiguity-triggered reranker (Unit 6)."""

from __future__ import annotations

import json
from types import SimpleNamespace

from conftest import make_store, make_ws
from ctx.digest.base import DigestContext, StreamView
from ctx.digest.jsonprof import JsonProfile
from ctx.digest.picker import PickerError, PickerRun, UnitCandidate, is_ambiguous
from ctx.digest.searchprof import SearchProfile


class _RecordingScorer:
    def __init__(self, scores_fn=None, *, fail: bool = False) -> None:
        self.calls = 0
        self.last_intent = ""
        self.last_command = ""
        self.last_question = None
        self.last_candidates: list[str] = []
        self._scores_fn = scores_fn
        self._fail = fail

    def score(
        self,
        intent: str,
        command: str,
        candidates: list[str],
        *,
        question: str | None = None,
    ) -> tuple[list[float], int | None]:
        self.calls += 1
        self.last_intent = intent
        self.last_command = command
        self.last_question = question
        self.last_candidates = list(candidates)
        if self._fail:
            raise PickerError("scorer down")
        if self._scores_fn is not None:
            return self._scores_fn(candidates), 42
        # Default: reverse-prefer later candidates cleanly.
        n = len(candidates)
        return [round((i + 1) / max(1, n), 4) for i in range(n)], 42


def _policy(mode: str = "model"):
    return SimpleNamespace(
        mode=mode,
        threshold=0.5,
        max_candidates=24,
        max_candidate_bytes=600,
        endpoint="http://127.0.0.1:9999/v1",
        model="fake",
        api_key_env="CTX_TEST_KEY",
        timeout_ms=1000,
    )


def _cands(scores: list[float]) -> list[UnitCandidate]:
    return [
        UnitCandidate(
            unit_id=f"u{i:02d}",
            label=f"item_{i}",
            text=f"candidate text {i} payload",
            heuristic_score=s,
        )
        for i, s in enumerate(scores)
    ]


def test_is_ambiguous_boundary() -> None:
    assert is_ambiguous([5.0] * 8, top_k=8) is False
    assert is_ambiguous([5.0] * 8 + [3.5, 1.0], top_k=8, margin=1.0) is False
    assert is_ambiguous([5.0] * 8 + [4.5, 1.0], top_k=8, margin=1.0) is True
    assert is_ambiguous([2.2] * 12, top_k=8, margin=1.0) is True


def test_unambiguous_skips_scorer_with_zero_calls() -> None:
    scorer = _RecordingScorer()
    run = PickerRun(_policy("model"), None, "rg pattern .", "auth", scorer=scorer)
    cands = _cands([5.0] * 8 + [1.0] * 4)
    picked = run.rerank_units(cands, top_k=8)
    assert [c.unit_id for c in picked] == [f"u{i:02d}" for i in range(8)]
    assert scorer.calls == 0


def test_ambiguous_model_shadow_and_fail_open() -> None:
    # Model mode invokes scorer once and returns reranked order.
    scorer = _RecordingScorer(
        lambda cs: [0.95 if "item_9" in c or "u09" in c or "candidate text 9" in c else 0.1 for c in cs]
    )
    cands = _cands([2.2] * 12)
    run_model = PickerRun(_policy("model"), None, "rg foo .", "needle", scorer=scorer)
    picked_m = run_model.rerank_units(cands, top_k=8, question="custom q?")
    assert scorer.calls == 1
    assert scorer.last_question == "custom q?"
    assert picked_m[0].unit_id == "u09"
    assert len(picked_m) == 8
    assert run_model.model_used is True

    # Shadow mode calls scorer for telemetry but preserves original heuristic order.
    scorer_s = _RecordingScorer(
        lambda cs: [0.99 if "candidate text 10" in c else 0.2 for c in cs]
    )
    run_shadow = PickerRun(_policy("shadow"), None, "rg foo .", "needle", scorer=scorer_s)
    picked_s = run_shadow.rerank_units(cands, top_k=8)
    assert scorer_s.calls == 1
    assert [c.unit_id for c in picked_s] == [f"u{i:02d}" for i in range(8)]
    assert run_shadow.model_used is False

    # Error fails open cleanly to heuristic top-k.
    scorer_bad = _RecordingScorer(fail=True)
    run_bad = PickerRun(_policy("model"), None, "rg foo .", "needle", scorer=scorer_bad)
    picked_bad = run_bad.rerank_units(cands, top_k=8)
    assert [c.unit_id for c in picked_bad] == [f"u{i:02d}" for i in range(8)]
    assert run_bad.record.get("error") == "scorer down"


def test_end_to_end_search_and_json_rerank_with_fake_picker(
    state_home, workspace_dir
) -> None:
    src = workspace_dir / "src"
    src.mkdir(parents=True, exist_ok=True)
    lines_out: list[str] = []
    for i in range(12):
        p = src / f"mod_{i:02d}.py"
        marker = "TARGET_SPECIAL_CALL" if i == 10 else f"other_call_{i}"
        p.write_text(f"def fn_{i:02d}(x):\n    return {marker}(x)\n", encoding="utf-8")
        lines_out.append(f"src/mod_{i:02d}.py:2:    return {marker}(x)")
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    out = "\n".join(lines_out) + "\n"
    ov = StreamView("stdout", len(out), 12, "text/plain", out, True)
    ev = StreamView("stderr", 0, 0, "text/plain", "", True)
    blob_s = store.put_blob(ov.text.encode("utf-8"))
    man = {
        "argv": ["rg", "-n", "call", "src"],
        "cwd": ".",
        "shell": False,
        "result": {"exitCode": 0},
        "streams": {"stdout": {"blob": f"sha256:{blob_s}", "bytes": ov.bytes, "lines": ov.lines}, "stderr": {"blob": "", "bytes": 0, "lines": 0}},
    }

    scorer_s = _RecordingScorer(
        lambda cs: [0.99 if "fn_10" in c or "TARGET_SPECIAL_CALL" in c else 0.1 for c in cs]
    )
    run_s = PickerRun(_policy("model"), None, "rg -n call src", "special call", scorer=scorer_s)
    ctx_s = DigestContext(ws=ws, manifest=man, stdout=ov, stderr=ev, focus_terms=("call",), store=store, picker=run_s)
    prof_s = SearchProfile()
    assert prof_s.detect(ctx_s)
    dig_s = prof_s.render(ctx_s)
    assert scorer_s.calls == 1
    assert "TARGET_SPECIAL_CALL" in dig_s

    # JsonProfile integration: 12 equal-score ambiguous rows, scorer promotes index 10.
    records = [
        {"id": i, "name": f"svc_{i:02d}", "env": "prod", "region": "us-east", "note": "TARGET_JSON_ROW" if i == 10 else "normal"}
        for i in range(12)
    ]
    j_raw = json.dumps(records)
    ov_j = StreamView("stdout", len(j_raw), 1, "application/json", j_raw, True)
    blob_j = store.put_blob(j_raw.encode("utf-8"))
    man_j = {
        "argv": ["curl", "https://api.test/svcs"],
        "cwd": ".",
        "shell": False,
        "result": {"exitCode": 0},
        "streams": {"stdout": {"blob": f"sha256:{blob_j}", "bytes": ov_j.bytes, "lines": ov_j.lines}, "stderr": {"blob": "", "bytes": 0, "lines": 0}},
    }
    scorer_j = _RecordingScorer(
        lambda cs: [0.99 if "TARGET_JSON_ROW" in c or "svc_10" in c else 0.1 for c in cs]
    )
    run_j = PickerRun(_policy("model"), None, "curl https://api.test/svcs", "prod", scorer=scorer_j)
    ctx_j = DigestContext(ws=ws, manifest=man_j, stdout=ov_j, stderr=ev, focus_terms=("prod",), store=store, picker=run_j)
    prof_j = JsonProfile()
    assert prof_j.detect(ctx_j)
    dig_j = prof_j.render(ctx_j)
    assert scorer_j.calls == 1
    assert "TARGET_JSON_ROW" in dig_j
