"""Named pricing degradation: ``unpriced_models`` / ``pricing_caveats`` in usage
and scorecard output, the Haiku 5.5 long-context card applied per request, and
the two doctor rows (window telemetry assumptions, git hardening reasons)."""

from __future__ import annotations

import json

import pytest

from ctx.usage import parse_claude_json, summarize_usage


# ------------------------------------------------------------------ usage JSON
def _claude_doc(**usage):
    return json.dumps({"type": "result", "result": "ok", "usage": usage})


def _parse(model, tmp_path, **usage):
    return parse_claude_json(_claude_doc(**usage), model=model, workspace_root=tmp_path)[1]


def test_usage_summary_lists_only_the_unknown_model_as_unpriced(tmp_path):
    tokens = {"input_tokens": 100, "output_tokens": 10}
    known = _parse("claude-sonnet-5-5", tmp_path, **tokens)
    unknown = _parse("totally-unknown-xyz", tmp_path, **tokens)
    assert known.price_matched is True and unknown.price_matched is False
    summary = summarize_usage([known, unknown])
    assert summary["unpriced_models"] == ["totally-unknown-xyz"]
    assert summary["pricing_caveats"] == []


def test_usage_summary_all_known_models_is_empty_list(tmp_path):
    tokens = {"input_tokens": 100, "output_tokens": 10}
    rows = [_parse("claude-opus-5-5", tmp_path, **tokens), _parse("claude-sonnet-5-5", tmp_path, **tokens)]
    assert summarize_usage(rows)["unpriced_models"] == []


def test_usage_summary_unpriced_models_are_sorted_and_deduplicated(tmp_path):
    rows = [
        _parse(m, tmp_path, input_tokens=1)
        for m in ("zzz-model", "aaa-model", "zzz-model", "claude-opus-5-5")
    ]
    assert summarize_usage(rows)["unpriced_models"] == ["aaa-model", "zzz-model"]
    assert summarize_usage(list(reversed(rows)))["unpriced_models"] == ["aaa-model", "zzz-model"]


def test_empty_model_is_named_unknown_when_priced_at_fallback(tmp_path):
    row = _parse("", tmp_path, input_tokens=5)
    assert summarize_usage([row])["unpriced_models"] == ["unknown"]


def test_host_reported_cost_has_no_price_row_to_describe():
    _, row = parse_claude_json(
        json.dumps({"result": "ok", "total_cost_usd": 0.5, "usage": {"input_tokens": 3}}),
        model="totally-unknown-xyz",
    )
    assert row.price_matched is None
    summary = summarize_usage([row])
    assert "unpriced_models" not in summary and "pricing_caveats" not in summary
    assert "price_matched" not in row.as_dict()


def test_as_dict_adds_pricing_fields_only_when_ctx_priced(tmp_path):
    d = _parse("totally-unknown-xyz", tmp_path, input_tokens=5).as_dict()
    assert d["model"] == "totally-unknown-xyz" and d["price_matched"] is False


def test_aggregate_usage_on_haiku_5_5_names_the_long_context_caveat(tmp_path):
    # Session totals far above 100K with no turn count: base rates are used (no
    # way to tell how many requests were above 100K) and the caveat names the
    # bound on the error instead of guessing.
    row = _parse("claude-haiku-5-5", tmp_path, input_tokens=2_000_000, output_tokens=10_000)
    assert row.cost_usd == pytest.approx((2_000_000 * 0.10 + 10_000 * 0.50) / 1e6)
    summary = summarize_usage([row])
    assert summary["pricing_caveats"] == [
        "claude-haiku-5-5: long-context rate card not applied to aggregate usage "
        "(request count unknown): may be up to 5x low"
    ]
    assert summary["unpriced_models"] == []
    other = _parse("claude-sonnet-5-5", tmp_path, input_tokens=1)
    assert summarize_usage([other])["pricing_caveats"] == []


# ------------------------------------------------------------------- scorecard
def _wire_record(seq, *, msgs, cre, read, inp=2, out=100, model="claude-sonnet-5-5"):
    return {
        "seq": seq, "path": "/v1/messages", "status": 200, "req_bytes": 1000,
        "messages": msgs, "model": model, "blocks": {}, "tools": {}, "tool_result_top": [],
        "usage": {
            "input_tokens": inp, "output_tokens": out,
            "cache_read_input_tokens": read, "cache_creation_input_tokens": cre,
        },
        "ms": {"connect": 0.0, "ttfb": 1000.0, "total": 2000.0},
        "reused_conn": seq > 1,
    }


def _write_wire(tmp_path, records):
    d = tmp_path / "proxy"
    d.mkdir()
    (d / "wire.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return d


def test_scorecard_unpriced_models_lists_only_the_unknown_one(tmp_path):
    from ctx.scorecard import compute_scorecard, render_scorecard

    d = _write_wire(tmp_path, [
        _wire_record(1, msgs=2, cre=1000, read=0, model="claude-sonnet-5-5"),
        _wire_record(2, msgs=4, cre=100, read=1000, model="mystery-model-9"),
        _wire_record(3, msgs=6, cre=100, read=1100, model="mystery-model-9"),
    ])
    sc = compute_scorecard(d)
    assert sc["unpriced_models"] == ["mystery-model-9"]
    assert "no price row (estimated rates): mystery-model-9" in render_scorecard(sc)


def test_scorecard_unpriced_models_empty_when_all_known(tmp_path):
    from ctx.scorecard import compute_scorecard, render_scorecard

    d = _write_wire(tmp_path, [
        _wire_record(1, msgs=2, cre=1000, read=0),
        _wire_record(2, msgs=4, cre=100, read=1000, model="claude-opus-5-5"),
    ])
    sc = compute_scorecard(d)
    assert sc["unpriced_models"] == []
    assert "no price row" not in render_scorecard(sc)


def test_scorecard_unpriced_models_sorted_and_names_a_missing_model(tmp_path):
    from ctx.scorecard import compute_scorecard

    d = _write_wire(tmp_path, [
        _wire_record(1, msgs=2, cre=10, read=0, model="zeta-model"),
        _wire_record(2, msgs=4, cre=10, read=10, model="alpha-model"),
        _wire_record(3, msgs=6, cre=10, read=20, model=""),
        _wire_record(4, msgs=8, cre=10, read=30, model="claude-opus-5-5"),
    ])
    assert compute_scorecard(d)["unpriced_models"] == ["alpha-model", "unknown", "zeta-model"]


def test_scorecard_applies_haiku_long_context_card_per_request(tmp_path):
    from ctx.scorecard import compute_scorecard

    # Per-request prompt: 2 + 99998 = 100000 exactly (base card), then
    # 1 + 100000 = 100001 (long card). Each request is judged on its own.
    d = _write_wire(tmp_path, [
        _wire_record(1, msgs=2, cre=0, read=99_998, inp=2, out=1000, model="claude-haiku-5-5"),
        _wire_record(2, msgs=4, cre=0, read=100_000, inp=1, out=1000, model="claude-haiku-5-5"),
    ])
    sc = compute_scorecard(d)
    base = (2 * 0.10 + 99_998 * 0.01 + 1000 * 0.50) / 1e6
    long_ = (1 * 0.50 + 100_000 * 0.05 + 1000 * 2.50) / 1e6
    assert sc["est_cost_usd"] == pytest.approx(round(base + long_, 4), abs=1e-4)
    # aggregate-priced at base it would have been ~0.0020 lower, so the card did apply
    agg = (3 * 0.10 + 199_998 * 0.01 + 2000 * 0.50) / 1e6
    assert sc["est_cost_usd"] > round(agg, 4) + 0.0003
    assert sc["unpriced_models"] == []


# ------------------------------------------------------------------ gain output
def test_gain_pricing_notes_name_fallback_and_long_context(tmp_path):
    from ctx.commands.admin import _gain_pricing_notes

    assert _gain_pricing_notes(None, tmp_path) == ([], [])
    assert _gain_pricing_notes("claude-sonnet-5-5", tmp_path) == ([], [])
    assert _gain_pricing_notes("totally-unknown-xyz", tmp_path) == (["totally-unknown-xyz"], [])
    assert _gain_pricing_notes("claude-haiku-5-5", tmp_path) == (
        [], ["claude-haiku-5-5: long-context rate card not applied to aggregate usage"],
    )


# ----------------------------------------------------------------- doctor rows
def _doctor_rows(tmp_path):
    from ctx.installer import doctor_checks
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(str(tmp_path))
    return {name: (ok, detail) for name, ok, detail in doctor_checks(ws)}


def _window_file(tmp_path, monkeypatch, doc):
    f = tmp_path / "window-telemetry.json"
    f.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setenv("CTX_WINDOW_FILE", str(f))


_WIN = {"model": "mystery-9", "context_tokens": 12_345, "context_limit": 200_000, "window_pct": 6.2}


def test_doctor_window_row_marks_an_assumed_window(tmp_path, monkeypatch):
    _window_file(tmp_path, monkeypatch, {**_WIN, "window_known": False})
    ok, detail = _doctor_rows(tmp_path)["window telemetry"]
    assert ok
    assert "tokens=12,345/200,000 (assumed: model not in catalog)" in detail


@pytest.mark.parametrize("extra", [{"window_known": True}, {}])
def test_doctor_window_row_unchanged_when_known_or_absent(tmp_path, monkeypatch, extra):
    _window_file(tmp_path, monkeypatch, {**_WIN, **extra})
    ok, detail = _doctor_rows(tmp_path)["window telemetry"]
    assert ok and "tokens=12,345/200,000" in detail and "assumed" not in detail


def test_doctor_window_row_assumed_without_token_count(tmp_path, monkeypatch):
    _window_file(tmp_path, monkeypatch, {"context_limit": 200_000, "window_known": False})
    ok, detail = _doctor_rows(tmp_path)["window telemetry"]
    assert ok and "limit=200,000 (assumed: model not in catalog)" in detail
    _window_file(tmp_path, monkeypatch, {"window_pct": 1.0, "window_known": False})
    assert "assumed: model not in catalog" in _doctor_rows(tmp_path)["window telemetry"][1]


@pytest.mark.parametrize("reason", ["timeout", "spawn_failed", "nonzero_exit", "unsafe_git"])
def test_doctor_git_row_names_the_actual_refusal_reason(tmp_path, monkeypatch, reason):
    from ctx import safegit

    monkeypatch.setattr(safegit, "hardening_check", lambda root=None: (False, reason))
    ok, detail = _doctor_rows(tmp_path)["git hardening"]
    assert ok is False
    assert detail == f"refused: {reason}"
    # a timeout is not a missing or outdated git: no such hint is attached to it
    assert "missing or too old" not in detail


def test_doctor_git_row_is_ok_when_git_is_not_installed(tmp_path, monkeypatch):
    monkeypatch.setenv("CTX_GIT", str(tmp_path / "nonexistent"))
    ok, detail = _doctor_rows(tmp_path)["git hardening"]
    assert ok is True
    assert detail == "git not installed; git-backed features use the walk fallback"


def _parse_turns(model, tmp_path, turns, **usage):
    doc = json.dumps({"type": "result", "result": "ok", "num_turns": turns, "usage": usage})
    return parse_claude_json(doc, model=model, workspace_root=tmp_path)[1]


def test_aggregate_haiku_5_5_uses_the_long_card_when_the_mean_prompt_is_above_100k(tmp_path):
    # 10 turns, 2M prompt tokens: a mean of 200K per request, above the 100K line.
    row = _parse_turns("claude-haiku-5-5", tmp_path, 10, input_tokens=2_000_000, output_tokens=10_000)
    assert row.cost_usd == pytest.approx((2_000_000 * 0.50 + 10_000 * 2.50) / 1e6)
    assert "mean prompt per request" in row.pricing_caveat
    assert "estimate" in row.pricing_caveat


def test_aggregate_haiku_5_5_keeps_base_rates_when_the_mean_prompt_is_at_most_100k(tmp_path):
    # 40 turns, 2M prompt tokens: a mean of 50K per request.
    row = _parse_turns("claude-haiku-5-5", tmp_path, 40, input_tokens=1_000_000,
                       cache_read_input_tokens=1_000_000, output_tokens=10_000)
    assert row.cost_usd == pytest.approx((1_000_000 * 0.10 + 1_000_000 * 0.01 + 10_000 * 0.50) / 1e6)
    assert "mean prompt per request" in row.pricing_caveat


def test_aggregate_without_a_long_card_is_unchanged_by_turns(tmp_path):
    a = _parse_turns("claude-sonnet-5-5", tmp_path, 3, input_tokens=900_000, output_tokens=1_000)
    b = _parse("claude-sonnet-5-5", tmp_path, input_tokens=900_000, output_tokens=1_000)
    assert a.cost_usd == b.cost_usd and a.pricing_caveat == b.pricing_caveat == ""


@pytest.mark.parametrize("model,row", [
    ("claude-opus-6", "opus"), ("claude-sonnet-7-1", "sonnet"), ("claude-haiku-6", "haiku"),
])
def test_versioned_id_on_a_generic_family_row_is_flagged_unpriced(model, row, tmp_path):
    from ctx import pricing

    price, matched = pricing.price_match(model)
    assert price.match == row and matched is False
    summary = summarize_usage([_parse(model, tmp_path, input_tokens=10, output_tokens=1)])
    assert summary["unpriced_models"] == [model]


def test_unversioned_family_name_still_counts_as_matched():
    from ctx import pricing

    assert pricing.price_match("opus") == (pricing.price_for("opus"), True)
    assert pricing.price_match("claude-opus-5-5")[1] is True
