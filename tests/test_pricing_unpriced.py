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
        _parse(m, tmp_path, input_tokens=1, output_tokens=0)
        for m in ("zzz-model", "aaa-model", "zzz-model", "claude-opus-5-5")
    ]
    assert summarize_usage(rows)["unpriced_models"] == ["aaa-model", "zzz-model"]
    assert summarize_usage(list(reversed(rows)))["unpriced_models"] == ["aaa-model", "zzz-model"]


def test_empty_model_is_named_unknown_when_priced_at_fallback(tmp_path):
    row = _parse("", tmp_path, input_tokens=5, output_tokens=0)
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
    d = _parse("totally-unknown-xyz", tmp_path, input_tokens=5, output_tokens=0).as_dict()
    assert d["model"] == "totally-unknown-xyz" and d["price_matched"] is False


def test_aggregate_usage_on_haiku_5_5_names_the_long_context_caveat(tmp_path):
    # Session totals far above 100K with no turn count: base rates are used (no
    # way to tell how many requests were above 100K) and the caveat names the
    # bound on the error instead of guessing.
    row = _parse("claude-haiku-5-5", tmp_path, input_tokens=2_000_000, output_tokens=10_000)
    assert row.cost_usd == pytest.approx((2_000_000 * 0.10 + 10_000 * 0.50) / 1e6)
    summary = summarize_usage([row])
    assert summary["pricing_caveats"] == [
        "claude-haiku-5-5: long-context rate card not applied (request count unknown), "
        "aggregate usage rated at base rates: may be up to 5x low"
    ]
    assert summary["unpriced_models"] == []
    other = _parse("claude-sonnet-5-5", tmp_path, input_tokens=1, output_tokens=0)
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
    assert "price row missing, generic or unusable (estimated rates): mystery-model-9" in render_scorecard(sc)


def test_scorecard_unpriced_models_empty_when_all_known(tmp_path):
    from ctx.scorecard import compute_scorecard, render_scorecard

    d = _write_wire(tmp_path, [
        _wire_record(1, msgs=2, cre=1000, read=0),
        _wire_record(2, msgs=4, cre=100, read=1000, model="claude-opus-5-5"),
    ])
    sc = compute_scorecard(d)
    assert sc["unpriced_models"] == []
    assert "price row missing" not in render_scorecard(sc)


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
    # Savings are rated on aggregate bytes at base rates: the caveat says in
    # which direction that can be off, and by how much at most (1.3.0 said
    # neither), in the one wording aggregate usage without a request count uses.
    caveat = (
        "claude-haiku-5-5: long-context rate card not applied (request count unknown), "
        "aggregate usage rated at base rates: may be up to 5x low"
    )
    assert _gain_pricing_notes("claude-haiku-5-5", tmp_path) == ([], [caveat])
    from ctx import pricing

    assert pricing.price_for("claude-haiku-5-5").cost_usd_aggregate(input_tokens=1)[1] == caveat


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


_EVEN_GROWTH_CAVEAT = (
    "claude-haiku-5-5: long-context rate card estimated for aggregate usage, "
    "assuming prompts grew evenly up to about the cached prompt size (from about "
    "zero without cache tokens): the exact figure can be up to 5x higher or "
    "lower (per-request figures, ctx stats --session, are exact)"
)


def _haiku_cost(inp, read, write, out, *, token_share, request_share):
    base = inp * 0.10 + read * 0.01 + write * 0.125
    long_ = inp * 0.50 + read * 0.05 + write * 0.625
    output = out * ((1 - request_share) * 0.50 + request_share * 2.50)
    return ((1 - token_share) * base + token_share * long_ + output) / 1e6


def test_aggregate_haiku_5_5_estimates_the_long_card_share_from_even_growth(tmp_path):
    # 10 requests, 1M prompt tokens: a mean of 100K. 148K written to the cache
    # plus a 2K uncached tail put the largest prompt at about 150K, so prompts
    # are taken to run evenly from 50K to 150K (the mean stays 100K).
    # (150K**2 - 100K**2) / (150K**2 - 50K**2) = 62.5% of the prompt tokens and
    # (150K - 100K) / (150K - 50K) = half the requests (their output) are above
    # the 100K line. The previous estimate assumed 0 to 200K: 75% of the tokens.
    row = _parse_turns("claude-haiku-5-5", tmp_path, 10, input_tokens=20_000,
                       cache_read_input_tokens=832_000, cache_creation_input_tokens=148_000,
                       output_tokens=10_000)
    assert row.cost_usd == pytest.approx(
        _haiku_cost(20_000, 832_000, 148_000, 10_000, token_share=0.625, request_share=0.5)
    )
    assert row.pricing_caveat == _EVEN_GROWTH_CAVEAT


def test_aggregate_cache_writes_past_twice_the_mean_assume_growth_from_zero(tmp_path):
    # Cache expiry rewrote every prompt: 2M written over 10 requests of a 200K
    # mean. The largest prompt cannot pass twice the mean (400K) with the mean
    # held, so prompts run from 0 to 400K: b = 100K / 400K = 0.25, 1 - b**2 =
    # 93.75% of the prompt tokens and 1 - b = 75% of the requests are above.
    row = _parse_turns("claude-haiku-5-5", tmp_path, 10, input_tokens=0,
                       cache_creation_input_tokens=2_000_000, output_tokens=10_000)
    assert row.cost_usd == pytest.approx(
        _haiku_cost(0, 0, 2_000_000, 10_000, token_share=0.9375, request_share=0.75)
    )


@pytest.mark.parametrize("prompt,share", [(90_000, 0.0), (110_000, 1.0)])
def test_aggregate_with_cache_reads_and_no_writes_reads_as_a_flat_session(tmp_path, prompt, share):
    # Every request read the same cached prefix and wrote nothing (a resumed,
    # already-cached session): the largest prompt was about the mean, so all
    # of it sits on one card. Exact for a flat session on either side of the
    # line (and no division by zero).
    read = prompt - 1_000
    row = _parse_turns("claude-haiku-5-5", tmp_path, 40, input_tokens=40 * 1_000,
                       cache_read_input_tokens=40 * read, output_tokens=40_000)
    assert row.cost_usd == pytest.approx(
        _haiku_cost(40 * 1_000, 40 * read, 0, 40_000, token_share=share, request_share=share)
    )
    one = {"input": 1_000, "cache_read": read, "cache_write": 0, "output": 1_000}
    assert row.cost_usd == pytest.approx(_haiku_exact([one] * 40))


def test_aggregate_without_cache_tokens_assumes_growth_from_zero(tmp_path):
    # Caching off, or a host that does not report it: no cache tokens say how
    # large the largest prompt was. An agent session still grows, so its 40
    # prompts are taken to rise in even steps from about zero, the largest at
    # 2 * mean * 40/41 and the smallest at 1/40 of that (the mean stays put).
    # Reading it as flat put a session that grew from 0 to 200K at 0.25x.
    row = _parse_turns("claude-haiku-5-5", tmp_path, 40, input_tokens=4_000_000,
                       output_tokens=40_000)
    top = 200_000 * 40 / 41
    start = 200_000 - top
    t = 100_000
    assert row.cost_usd == pytest.approx(_haiku_cost(
        4_000_000, 0, 0, 40_000,
        token_share=(top * top - t * t) / (top * top - start * start),
        request_share=(top - t) / (top - start),
    ))
    assert row.pricing_caveat == _EVEN_GROWTH_CAVEAT


@pytest.mark.parametrize("prompt", [50_000, 90_000, 100_000, 110_000, 150_000])
def test_one_request_without_cache_tokens_is_priced_exactly(tmp_path, prompt):
    # One request is its own prompt: nothing grew. Assuming growth from zero
    # to twice the mean regardless of the count put a 90K prompt 3.7x high.
    row = _parse_turns("claude-haiku-5-5", tmp_path, 1, input_tokens=prompt, output_tokens=1_000)
    assert row.cost_usd == pytest.approx(_haiku_exact(_haiku_rows([prompt], 1_000, cached=False)))


def test_aggregate_haiku_5_5_keeps_base_rates_when_twice_the_mean_prompt_is_at_most_100k(tmp_path):
    # 40 requests, 2M prompt tokens: a mean of 50K, so under even growth no
    # prompt passes 100K and every token is on the base card.
    row = _parse_turns("claude-haiku-5-5", tmp_path, 40, input_tokens=1_000_000,
                       cache_read_input_tokens=1_000_000, output_tokens=10_000)
    assert row.cost_usd == pytest.approx((1_000_000 * 0.10 + 1_000_000 * 0.01 + 10_000 * 0.50) / 1e6)
    assert row.pricing_caveat == _EVEN_GROWTH_CAVEAT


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


# --------------------------------------- review fixes to 1.3.0's pricing fix
def _write_prices(root, rows):
    (root / ".ctx-prices.json").write_text(json.dumps({"models": rows}), encoding="utf-8")


def _house_row(match, *, inp, out, **extra):
    return {"match": match, "vendor": "house", "tier": "custom", "in": inp, "out": out,
            "cache_write": inp, "cache_read": inp / 10, "source": "https://example.invalid/prices",
            **extra}


@pytest.mark.parametrize("model,family", [("claude-opus-9", "claude"), ("deepseek-v3", "deepseek")])
def test_a_family_row_the_repo_priced_counts_as_priced(tmp_path, model, family):
    # The generic-family check exists for the SHIPPED table's old unversioned
    # rows. A repo that prices a whole family in .ctx-prices.json has priced
    # every version of it; reporting those ids as unpriced was wrong.
    from ctx import pricing

    assert pricing.price_match(model)[1] is False  # shipped table alone: a guess
    _write_prices(tmp_path, [_house_row(family, inp=1.0, out=2.0)])
    price, matched = pricing.price_match(model, workspace_root=tmp_path)
    assert (price.match, price.input, matched) == (family, 1.0, True)
    summary = summarize_usage([_parse(model, tmp_path, input_tokens=10, output_tokens=1)])
    assert summary["unpriced_models"] == []


def test_shipped_family_rows_stay_guesses_beside_a_repo_override(tmp_path):
    from ctx import pricing

    _write_prices(tmp_path, [_house_row("deepseek", inp=1.0, out=2.0)])
    price, matched = pricing.price_match("claude-opus-6", workspace_root=tmp_path)
    assert price.match == "opus" and matched is False


def test_the_repo_row_marker_never_shows_in_a_dumped_table(tmp_path):
    from ctx import pricing

    row = _house_row("deepseek", inp=1.0, out=2.0)
    _write_prices(tmp_path, [row, "not a row"])
    dumped = json.loads(json.dumps(pricing.load_table(tmp_path)))
    assert dumped["models"][0] == row  # exactly what the user wrote
    assert "not a row" not in dumped["models"]  # a non-object row is dropped


def _haiku_rows(prompts, out_each=None, *, cached=True):
    """Per-request usage of a session whose prompts are ``prompts``, shaped as
    Claude Code's are with caching: request i reads the prefix the previous
    request cached, writes what grew, and sends a 1-3K uncached tail. Output
    is ``out_each`` per request, or 1-2K. ``cached=False``: all input."""
    rows, prefix = [], 0
    for i, prompt in enumerate(prompts):
        out = (1_000 + (i * 389) % 1_001) if out_each is None else out_each
        if not cached:
            rows.append({"input": prompt, "cache_read": 0, "cache_write": 0, "output": out})
            continue
        tail = 1_000 + (i * 737) % 2_001
        cached_now = max(prefix, prompt - tail, 0)
        rows.append({"input": prompt - cached_now, "cache_read": prefix,
                     "cache_write": cached_now - prefix, "output": out})
        prefix = cached_now
    return rows


def _haiku_exact(rows):
    from ctx import pricing

    return sum(pricing.cost_usd_request(r, "claude-haiku-5-5") for r in rows)


def _haiku_estimate(rows):
    from ctx import pricing

    return pricing.price_for("claude-haiku-5-5").cost_usd_aggregate(
        input_tokens=sum(r["input"] for r in rows),
        cache_read_tokens=sum(r["cache_read"] for r in rows),
        cache_write_tokens=sum(r["cache_write"] for r in rows),
        output_tokens=sum(r["output"] for r in rows),
        requests=len(rows),
    )[0]


def _ramp(first, last, n):
    return [round(first + (last - first) * k / (n - 1)) for k in range(n)]


@pytest.mark.parametrize("prompts", [
    [round(200_000 * k / 39) for k in range(40)],   # 0 .. 200K over 40 requests
    [5_000 * k for k in range(1, 41)],               # 5K .. 200K
    [round(150_000 * k / 39) for k in range(40)],   # 0 .. 150K
    _ramp(20_000, 300_000, 80),
    _ramp(20_000, 150_000, 60),
], ids=["0-200K", "5K-200K", "0-150K", "20K-300K", "20K-150K"])
@pytest.mark.parametrize("out_each", [0, 2_000, None], ids=["out0", "out2K", "out1-2K"])
def test_even_growth_estimate_tracks_the_exact_sum_on_a_growing_session(prompts, out_each):
    # A cached session whose prompt grows with its transcript across 100K is
    # the shape the estimate assumes: it lands within 15% of the per-request
    # sum (1.04x to 1.14x here; prompt tokens take one share in every
    # category, while the per-request cache writes are spread like requests,
    # so it reads a little high). 1.3.0's fix read 0.25x to 1.3x on all-input
    # versions of the first three, depending on which side of 100K the mean
    # fell. All-input rows (no cache tokens) assume growth from zero, which
    # these sessions nearly are.
    rows = _haiku_rows(prompts, out_each)
    assert _haiku_estimate(rows) == pytest.approx(_haiku_exact(rows), rel=0.15)
    rows = _haiku_rows(prompts, out_each, cached=False)
    assert _haiku_estimate(rows) == pytest.approx(_haiku_exact(rows), rel=0.15)


@pytest.mark.parametrize("prompts,expiry_at", [
    (_ramp(30_000, 95_000, 60), 30),
    (_ramp(60_000, 95_000, 60), 30),
    ([90_000] * 50, 30),
], ids=["30K-95K", "60K-95K", "flat-50x90K"])
def test_one_cache_expiry_reads_high_within_the_caveat_bound(prompts, expiry_at):
    # A known limit, kept in the docstring and the caveat: a cache that
    # expires is rewritten whole, the cache-write total then overstates the
    # largest prompt, and the estimate falls back to growth from zero, which
    # reads high on a session that never passed 100K (about 2x to 3.4x
    # here). It stays inside the caveat's 5x bound.
    rows = _haiku_rows(prompts)
    r = rows[expiry_at]
    rows[expiry_at] = {**r, "cache_read": 0, "cache_write": r["cache_write"] + r["cache_read"]}
    ratio = _haiku_estimate(rows) / _haiku_exact(rows)
    assert 1.5 < ratio <= 5


@pytest.mark.parametrize("n,low,high", [(10, 0.65, 1.45), (12, 0.7, 1.35)])
def test_even_growth_estimate_on_a_short_session_stays_in_its_documented_range(n, low, high):
    # The 15% figure holds from about 30 requests. A short node (the
    # orchestrator's default claim is 12 turns) is off by more, within the
    # range the docstring states: 0.7x to 1.4x at 10 requests.
    ratios = [
        _haiku_estimate(rows) / _haiku_exact(rows)
        for a in (0, 20_000, 45_000, 80_000, 95_000)
        for b in (101_000, 120_000, 150_000, 300_000)
        for rows in [_haiku_rows(_ramp(a, b, n))]
    ]
    assert low < min(ratios) and max(ratios) < high


def test_a_cached_session_ending_just_under_the_line_reads_a_little_high():
    # A known limit: the largest prompt is read as the cache writes plus the
    # MEAN uncached tail, so a session whose last prompt sits within one tail
    # of 100K is put partly on the long card (up to about 1.3x high).
    rows = _haiku_rows(_ramp(90_000, 100_000, 12))
    assert _haiku_exact(rows) == pytest.approx(sum(
        (r["input"] * 0.10 + r["cache_read"] * 0.01 + r["cache_write"] * 0.125 + r["output"] * 0.50) / 1e6
        for r in rows
    ))  # every request on the base card
    assert 1.0 < _haiku_estimate(rows) / _haiku_exact(rows) < 1.35


def test_a_session_that_jumps_across_the_line_reads_low_within_the_caveat_bound():
    # A known limit: 90 small prompts then 10 large ones are not even growth.
    # The estimate reads low (about 0.4x to 0.6x), inside the caveat's 5x.
    for lo, hi, a, b in ((30_000, 150_000, 90, 10), (30_000, 120_000, 50, 50)):
        rows = _haiku_rows([lo] * a + [hi] * b)
        assert 0.2 < _haiku_estimate(rows) / _haiku_exact(rows) < 0.7


@pytest.mark.parametrize("tokens", [int(2e160), 10 ** 400, float("inf")])
def test_aggregate_estimate_never_returns_nan_on_corrupt_totals(tmp_path, tokens):
    # A corrupt envelope (a 160-digit count, or JSON Infinity, which json
    # accepts): top * top used to overflow to inf and inf / inf gave nan, and
    # nan fails every budget comparison. The figure is large or infinite,
    # never nan.
    import math

    from ctx import pricing

    p = pricing.price_for("claude-haiku-5-5")
    try:
        cost = p.cost_usd_aggregate(cache_write_tokens=tokens, requests=2)[0]
    except OverflowError:
        return  # an int too large for a float is refused before any share is taken
    assert not math.isnan(cost) and cost > 0



@pytest.mark.parametrize("prompts", [
    _ramp(30_000, 95_000, 60),
    _ramp(14_000, 97_000, 60),
    _ramp(60_000, 95_000, 60),
    [90_000] * 50,
    [99_000] * 100,
], ids=["30K-95K", "14K-97K", "60K-95K", "flat-50x90K", "flat-100x99K"])
def test_cached_session_that_stays_under_100k_is_priced_exactly(prompts):
    # A session starts at its system prompt, not at zero. Assuming growth
    # from zero to twice the mean put these 1.6x to 3.6x high although no
    # request passed 100K; the cache writes show the largest prompt is under
    # the line, so every token is on the base card, as it was.
    rows = _haiku_rows(prompts)
    assert _haiku_estimate(rows) == pytest.approx(_haiku_exact(rows))


def test_even_growth_estimate_has_no_step_at_the_threshold():
    # 20 requests at 100K and one at 120K: the mean (~101K) is just over the
    # line, and 1.3.0's fix put the whole aggregate on the long card: 4.1x the
    # exact figure for all-input rows, 3.7x for these cached rows (the one
    # long request carries a 20K cache write, a larger share of the bill).
    # The estimate is lower, though still well above the exact figure: the
    # cache writes say the largest prompt was about 120K, and a session
    # growing evenly from 82K to 120K has the same totals with over half its
    # prompt tokens on the long card, so no figure from totals alone can be
    # close for both. The caveat's bound (5x either way) covers it.
    from ctx import pricing

    p = pricing.price_for("claude-haiku-5-5")
    rows = _haiku_rows([100_000] * 20 + [120_000], 1_000)
    exact = _haiku_exact(rows)
    # 1.3.0's fix: the whole aggregate on the long card.
    old = sum(
        (r["input"] * 0.50 + r["cache_read"] * 0.05 + r["cache_write"] * 0.625 + r["output"] * 2.50) / 1e6
        for r in rows
    )
    est = _haiku_estimate(rows)
    assert old / exact > 3.5
    assert 1 < est / exact < 3.5 and est < old
    # Continuous for a session the cache writes show grew: one token more
    # across the mean moves the estimate a hair. (A flat one, top == start,
    # is all on one card: exact when every request sits on one side.)
    at = p.cost_usd_aggregate(input_tokens=40_000, cache_write_tokens=150_000,
                              cache_read_tokens=1_810_000, requests=20)[0]
    over = p.cost_usd_aggregate(input_tokens=40_000, cache_write_tokens=150_000,
                                cache_read_tokens=1_810_020, requests=20)[0]
    assert over == pytest.approx(at, rel=1e-4)


def test_codex_turns_are_not_used_as_the_request_count(tmp_path):
    # A Codex turn.completed closes a USER turn of many API requests. Taking
    # turns as requests overstated the mean prompt per request: here 2 turns
    # of 300K would read as two 300K requests and price most of it long.
    from ctx.usage import parse_codex_jsonl

    card = {"above_prompt_tokens": 100_000, "in": 2.0, "out": 4.0, "cache_write": 2.0, "cache_read": 0.2}
    _write_prices(tmp_path, [_house_row("gpt-5.6-terra", inp=1.0, out=2.0, long_context=card)])
    turn = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 300_000, "output_tokens": 1_000}})
    _, row = parse_codex_jsonl(f"{turn}\n{turn}\n", model="gpt-5.6-terra", workspace_root=tmp_path)
    assert row.turns == 2  # still recorded for the steward
    assert row.cost_usd == pytest.approx((600_000 * 1.0 + 2_000 * 2.0) / 1e6)
    assert row.pricing_caveat == (
        "gpt-5.6-terra: long-context rate card not applied (request count unknown), "
        "aggregate usage rated at base rates: may be up to 2x low"
    )


_OPUS_5_5_WIRE = {"msgs": 2, "cre": 0, "read": 0, "inp": 1_000_000, "out": 0, "model": "claude-opus-5-5"}


def test_scorecard_prices_with_the_repo_override(tmp_path):
    from ctx.scorecard import compute_scorecard

    d = _write_wire(tmp_path, [_wire_record(1, **_OPUS_5_5_WIRE)])
    assert compute_scorecard(d)["est_cost_usd"] == pytest.approx(4.0)  # shipped $4/M
    _write_prices(tmp_path, [_house_row("claude-opus-5-5", inp=1.0, out=2.0)])
    assert compute_scorecard(d, tmp_path)["est_cost_usd"] == pytest.approx(1.0)


def _override_workspace(tmp_path):
    ws = tmp_path / "proj"
    ws.mkdir()
    (ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    _write_prices(ws, [_house_row("claude-opus-5-5", inp=1.0, out=2.0)])
    proxy = ws / ".ctx-session-reads" / "proxy"
    proxy.mkdir(parents=True)
    (proxy / "wire.jsonl").write_text(json.dumps(_wire_record(1, **_OPUS_5_5_WIRE)) + "\n", encoding="utf-8")
    return ws


def test_stats_session_prices_with_the_repo_override(tmp_path, capsys):
    from ctx.cli import main

    ws = _override_workspace(tmp_path)
    assert main(["--workspace", str(ws), "stats", "--session"]) == 0
    assert "est cost $1.000" in capsys.readouterr().out


def test_session_end_scorecard_prices_with_the_repo_override(tmp_path):
    from ctx.wrap import _emit_scorecard

    ws = _override_workspace(tmp_path)
    _emit_scorecard(ws)
    history = (ws / ".ctx-session-reads" / "scorecards.jsonl").read_text(encoding="utf-8")
    assert json.loads(history.splitlines()[-1])["est_cost_usd"] == pytest.approx(1.0)


# A repo row whose rates are not prices: a placeholder, null, an int no float
# holds, infinity, a negative number. Skipped, never raised on.
_BAD_RATES = ["TBD", None, int("9" * 400), float("inf"), -1.0]
_BAD_IDS = ["TBD", "null", "400-digit-int", "infinity", "negative"]


@pytest.mark.parametrize("bad", _BAD_RATES, ids=_BAD_IDS)
def test_a_repo_row_with_a_bad_rate_falls_through_to_the_next_row(tmp_path, bad):
    from ctx import pricing

    _write_prices(tmp_path, [{"match": "claude-opus-5-5", "in": bad, "out": 20}])
    price, matched = pricing.price_match("claude-opus-5-5", workspace_root=tmp_path)
    # the shipped claude-opus-5-5 row prices it, but not as the repo meant
    assert (price.match, price.input, matched) == ("claude-opus-5-5", 4.0, False)
    # a model with no later row reaches the fallback
    _write_prices(tmp_path, [{"match": "house-model", "in": 1.0, "out": bad}])
    price, matched = pricing.price_match("house-model-1", workspace_root=tmp_path)
    assert (price.vendor, price.input, matched) == ("unknown", 3.0, False)


@pytest.mark.parametrize("missing", ["in", "out", "cache_write", "cache_read"])
def test_a_repo_row_missing_a_rate_falls_through_like_a_bad_one(tmp_path, missing):
    # A missing rate used to read as $0 and count as priced: a row with only
    # in and out billed every cache token at nothing, 18x low on a cached
    # session, and nothing said so. It is skipped and flagged like a null.
    from ctx import pricing

    row = {"match": "claude-opus-5-5", "in": 1.0, "out": 2.0, "cache_write": 1.25, "cache_read": 0.1}
    del row[missing]
    (tmp_path / ".ctx-prices.json").write_text(json.dumps({"models": [row]}), encoding="utf-8")
    price, matched = pricing.price_match("claude-opus-5-5", workspace_root=tmp_path)
    assert price.input == 4.0 and price.cache_read == 0.20  # the shipped row
    assert matched is False


@pytest.mark.parametrize("bad", _BAD_RATES, ids=_BAD_IDS)
def test_a_repo_fallback_with_a_bad_rate_keeps_the_shipped_fallback(tmp_path, bad):
    from ctx import pricing

    doc = {"models": [], "fallback": {"in": bad, "out": 1.0, "cache_write": 1.0, "cache_read": 0.1}}
    (tmp_path / ".ctx-prices.json").write_text(json.dumps(doc), encoding="utf-8")
    assert pricing.load_table(tmp_path)["fallback"] == pricing.load_table()["fallback"]
    price, matched = pricing.price_match("house-model-1", workspace_root=tmp_path)
    assert (price.input, price.output, matched) == (3.0, 15.0, False)
    # a bad fallback handed in directly still cannot raise
    price, matched = pricing.price_match("house-model-1", table={"models": [], "fallback": doc["fallback"]})
    assert (price.input, matched) == (3.0, False)


def _bad_override_workspace(tmp_path, bad):
    ws = _override_workspace(tmp_path)
    _write_prices(ws, [{"match": "claude-opus-5-5", "in": bad, "out": 20, "cache_write": 5, "cache_read": 0.4}])
    return ws


@pytest.mark.parametrize("bad", _BAD_RATES[:3], ids=_BAD_IDS[:3])
def test_stats_session_survives_a_repo_row_with_a_bad_rate(tmp_path, capsys, bad):
    from ctx.cli import main

    ws = _bad_override_workspace(tmp_path, bad)
    assert main(["--workspace", str(ws), "stats", "--session"]) == 0
    out = capsys.readouterr().out
    assert "est cost $4.000" in out  # the shipped row, $4/M
    assert "price row missing, generic or unusable (estimated rates): claude-opus-5-5" in out


@pytest.mark.parametrize("bad", _BAD_RATES[:3], ids=_BAD_IDS[:3])
def test_session_end_scorecard_survives_a_repo_row_with_a_bad_rate(tmp_path, bad):
    from ctx.wrap import _emit_scorecard

    ws = _bad_override_workspace(tmp_path, bad)
    _emit_scorecard(ws)
    history = (ws / ".ctx-session-reads" / "scorecards.jsonl").read_text(encoding="utf-8")
    last = json.loads(history.splitlines()[-1])
    assert last["est_cost_usd"] == pytest.approx(4.0)
    assert last["unpriced_models"] == ["claude-opus-5-5"]


@pytest.mark.parametrize("raw", ["Infinity", "NaN", "1" + "0" * 400, "-Infinity", "1e999"])
def test_a_corrupt_usage_count_never_fails_the_parse(tmp_path, raw):
    # json accepts Infinity, NaN and integers too large for a float; int(inf)
    # or a 400-digit count used to raise out of parse_claude_json and fail
    # the node launch. A count is held to a ceiling (or read as 0 for NaN and
    # negatives), and a host dollar figure that is not finite is ignored, so
    # every figure stays finite.
    import math

    doc = (f'{{"type": "result", "result": "ok", "num_turns": 2, "total_cost_usd": {raw}, '
           f'"usage": {{"input_tokens": {raw}, "cache_creation_input_tokens": {raw}, "output_tokens": 1}}}}')
    row = parse_claude_json(doc, model="claude-haiku-5-5", workspace_root=tmp_path)[1]
    assert row is not None
    assert math.isfinite(row.cost_usd) and row.cost_usd >= 0
    summarize_usage([row])
