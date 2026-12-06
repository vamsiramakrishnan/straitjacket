"""Acceptance: host-neutral, data-driven model pricing.

The table must resolve the small/standard/premium tier of every supported
host from the shipped data file, match on tier tokens (not substrings),
honour repo overrides, and always fail open to a vendor-neutral fallback."""

import json
import re

import pytest

from ctx import pricing


def test_shipped_table_covers_three_vendors():
    tbl = pricing.load_table()
    vendors = {r["vendor"] for r in tbl["models"]}
    assert {"anthropic", "google", "openai"} <= vendors
    assert tbl["fallback"]["in"] > 0  # unknown model never prices at zero


def test_resolution_is_host_neutral():
    cases = {
        # Sourced list prices (platform.claude.com pricing page, snapshot
        # 2026-11-03): Opus 4.8 is $5/M input. The earlier 15.0 pin was the
        # bare `opus` fallback row, i.e. stale data, not a published price.
        "claude-opus-4-8": ("anthropic", 5.0),
        "claude-sonnet-5": ("anthropic", 2.0),
        "claude-haiku-4-5-20251001": ("anthropic", 1.0),
        "gemini-3.5-flash": ("google", 1.50),
        "gemini-3.1-flash-lite": ("google", 0.25),
        "gemini-3-pro": ("google", 2.00),
        "gpt-5.5": ("openai", 5.00),
        "gpt-5.4-nano": ("openai", 0.20),
        "gpt-5.3-codex": ("openai", 1.75),
    }
    for model, (vendor, inprice) in cases.items():
        p = pricing.price_for(model)
        assert p.vendor == vendor, f"{model} -> {p.vendor}"
        assert abs(p.input - inprice) < 1e-9, f"{model} in=${p.input}"


def test_lite_matches_before_flash():
    # flash-lite must not be captured by the generic 'flash' row.
    assert pricing.price_for("gemini-3.1-flash-lite").tier == "economy"
    assert pricing.price_for("gemini-3.5-flash").tier == "standard"


def test_version_specific_flash_prices_differ():
    # 3.5-flash, 3.7/3.8-flash, 4-hydrogen, and 3-flash have distinct SKU rates.
    assert pricing.price_for("gemini-3.5-flash").input == 1.50
    assert pricing.price_for("gemini-3-flash").input == 0.50
    p37 = pricing.price_for("gemini-3.7-flash")
    p38 = pricing.price_for("gemini-3.8-flash")
    p4h = pricing.price_for("gemini-4-hydrogen")
    assert (p37.input, p37.output, p37.cache_read) == (1.50, 7.50, 0.15)
    assert (p38.input, p38.output, p38.cache_read) == (1.50, 7.50, 0.15)
    assert (p4h.input, p4h.output, p4h.cache_read) == (1.50, 7.50, 0.075)


def test_unknown_model_uses_fallback():
    p = pricing.price_for("totally-unknown-model-xyz")
    assert p.vendor == "unknown"
    assert p.input > 0


def test_empty_model_uses_fallback():
    assert pricing.price_for("").vendor == "unknown"


def test_cost_prices_token_categories_independently():
    # cache reads cheap, cache writes premium, priced separately.
    c = pricing.cost_usd(
        {"input": 1_000_000, "cache_read": 1_000_000,
         "cache_write": 1_000_000, "output": 1_000_000},
        "claude-sonnet-5",
    )
    # Sonnet 5: 2.0 + 0.20 + 2.50 + 10.0 = 14.70
    assert abs(c - 14.70) < 1e-9


def test_repo_override_wins(tmp_path):
    (tmp_path / ".ctx-prices.json").write_text(
        json.dumps({
            "models": [{"match": "gemini-3.5-flash", "vendor": "google",
                        "tier": "custom", "in": 0.99, "out": 9.0,
                        "cache_write": 0.99, "cache_read": 0.1}],
        }),
        encoding="utf-8",
    )
    p = pricing.price_for("gemini-3.5-flash", workspace_root=tmp_path)
    assert p.input == 0.99 and p.tier == "custom"
    # a model the override doesn't mention still falls through to shipped rows
    assert pricing.price_for("claude-opus-4-8", workspace_root=tmp_path).input == 5.0


def test_override_can_replace_fallback(tmp_path):
    (tmp_path / ".ctx-prices.json").write_text(
        json.dumps({"fallback": {"vendor": "house", "tier": "flat",
                                  "in": 2.0, "out": 8.0,
                                  "cache_write": 2.0, "cache_read": 0.2}}),
        encoding="utf-8",
    )
    p = pricing.price_for("some-unlisted-model", workspace_root=tmp_path)
    assert p.vendor == "house" and p.input == 2.0


def test_only_the_implemented_override_is_promised(tmp_path):
    """R14, docs-vs-code guard. The module docstring and the shipped data
    file both advertised a ``[pricing]`` block in ctx.toml; nothing anywhere
    read one, so a user following the documentation got silently ignored
    prices. ``.ctx-prices.json`` is the single override seam.

    If a ``[pricing]`` reader is ever implemented, this test must be updated
    deliberately — that is the point of pinning both halves: the promise and
    the behaviour must move together.
    """
    doc = pricing.__doc__ or ""
    assert "no ``[pricing]`` block" in doc, (
        "the docstring must state that ctx.toml carries no [pricing] block, "
        "not advertise one that no code reads"
    )
    shipped = json.loads(pricing._shipped_data_path().read_text(encoding="utf-8"))
    assert "[pricing]" not in str(shipped.get("note", ""))

    # Behaviour: a workspace ctx.toml (with or without a [pricing] block)
    # never moves a price — only .ctx-prices.json does.
    (tmp_path / "ctx.toml").write_text(
        'version = 1\n\n[pricing]\nmodels = [{match = "gemini-3.5-flash", in = 99.0}]\n',
        encoding="utf-8",
    )
    assert pricing.price_for("gemini-3.5-flash", workspace_root=tmp_path).input == 1.50


# ----------------------------------------------------- versioned Claude rows
#: id -> (input, output, cache_write, cache_read, tier); the sourced snapshot.
_CLAUDE_ROWS = {
    "claude-fable-5-2": (8.0, 40.0, 10.0, 0.20, "premium"),
    "claude-mythos-5-2": (8.0, 40.0, 10.0, 0.20, "premium"),
    "claude-fable-5-1": (10.0, 50.0, 12.5, 0.25, "premium"),
    "claude-mythos-5-1": (10.0, 50.0, 12.5, 0.25, "premium"),
    "claude-fable-5": (10.0, 50.0, 12.5, 1.00, "premium"),
    "claude-mythos-5": (10.0, 50.0, 12.5, 1.00, "premium"),
    "claude-opus-5-5": (4.0, 20.0, 5.0, 0.20, "premium"),
    "claude-opus-5": (5.0, 25.0, 6.25, 0.50, "premium"),
    "claude-opus-4-8": (5.0, 25.0, 6.25, 0.50, "premium"),
    "claude-opus-4-7": (5.0, 25.0, 6.25, 0.50, "premium"),
    "claude-opus-4-6": (5.0, 25.0, 6.25, 0.50, "premium"),
    "claude-opus-4-5": (5.0, 25.0, 6.25, 0.50, "premium"),
    "claude-opus-4-1": (15.0, 75.0, 18.75, 1.50, "premium"),
    "claude-opus-4": (15.0, 75.0, 18.75, 1.50, "premium"),
    "claude-sonnet-5-5": (2.0, 10.0, 2.5, 0.10, "standard"),
    "claude-sonnet-5": (2.0, 10.0, 2.5, 0.20, "standard"),
    "claude-sonnet-4-6": (3.0, 15.0, 3.75, 0.30, "standard"),
    "claude-sonnet-4-5": (3.0, 15.0, 3.75, 0.30, "standard"),
    "claude-sonnet-4": (3.0, 15.0, 3.75, 0.30, "standard"),
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01, "economy"),
    "claude-haiku-4-5": (1.0, 5.0, 1.25, 0.10, "economy"),
}


@pytest.mark.parametrize("model", sorted(_CLAUDE_ROWS))
def test_versioned_claude_rows_resolve_exactly(model):
    i, o, cw, cr, tier = _CLAUDE_ROWS[model]
    p, matched = pricing.price_match(model)
    assert matched and p.vendor == "anthropic" and p.tier == tier
    got = (p.input, p.output, p.cache_write, p.cache_read)
    assert all(abs(a - b) < 1e-9 for a, b in zip(got, (i, o, cw, cr))), (model, got)
    assert p.match == model  # the versioned row won, not a bare-tier fallback


@pytest.mark.parametrize("spelling,row", [
    ("claude-opus-5-5-20261101", "claude-opus-5-5"),      # dated suffix
    ("claude-haiku-4-5-20251001", "claude-haiku-4-5"),
    ("claude-sonnet-5[1m]", "claude-sonnet-5"),           # 1M marker
    ("claude-sonnet-5-5[1m]", "claude-sonnet-5-5"),
    ("anthropic/claude-sonnet-5.5", "claude-sonnet-5-5"),  # gateway + dotted
    ("claude-sonnet-4.6", "claude-sonnet-4-6"),            # hosts.py dotted style
    ("CLAUDE-OPUS-5-5", "claude-opus-5-5"),
    # the 4.x ids that used to fall through to the bare `opus` / `sonnet` rows
    ("claude-opus-4-5-20251101", "claude-opus-4-5"),
    ("claude-opus-4-1-20250805", "claude-opus-4-1"),
    ("claude-opus-4-20250514", "claude-opus-4"),
    ("claude-sonnet-4-5-20250929", "claude-sonnet-4-5"),
    ("claude-sonnet-4-20250514", "claude-sonnet-4"),
    ("claude-opus-4.5", "claude-opus-4-5"),
    ("anthropic/claude-opus-4-1", "claude-opus-4-1"),
    ("claude-opus-4-6-20260101", "claude-opus-4-6"),   # 4-6 must not fall into bare `claude-opus-4`
    ("claude-sonnet-4-6-20260101", "claude-sonnet-4-6"),
])
def test_id_spellings_resolve_to_the_same_row(spelling, row):
    assert pricing.price_for(spelling).match == row


def test_a_trailing_numeral_does_not_run_into_another_numeral():
    # `claude-opus-5` must not claim `claude-opus-55`; only the bare row applies.
    assert pricing.price_for("claude-opus-55").match == "opus"
    assert pricing.price_for("claude-haiku-4-50").match == "haiku"


@pytest.mark.parametrize("model", [
    "claude-opus-4-5", "claude-opus-4-1", "claude-opus-4", "claude-sonnet-4-5", "claude-sonnet-4",
    "claude-opus-4-5-20251101", "claude-opus-4-1-20250805", "claude-opus-4-20250514",
    "claude-sonnet-4-5-20250929", "claude-sonnet-4-20250514",
])
def test_claude_4x_ids_match_their_own_row_not_the_bare_fallback(model):
    p, matched = pricing.price_match(model)
    assert matched is True
    assert p.match not in ("opus", "sonnet", "haiku"), (model, p.match)
    assert p.match == re.sub(r"-\d{8}$", "", model)


def test_opus_4_5_is_priced_at_5_25_not_the_bare_opus_row():
    p = pricing.price_for("claude-opus-4-5-20251101")
    assert (p.input, p.output, p.cache_write, p.cache_read) == (5.0, 25.0, 6.25, 0.50)


def test_shorter_claude_rows_never_precede_a_more_specific_row():
    claude = [r["match"] for r in pricing.load_table()["models"]
              if str(r.get("match", "")).startswith("claude-")]
    assert "claude-opus-4" in claude and "claude-sonnet-4" in claude
    for i, shorter in enumerate(claude):
        for longer in claude[i + 1:]:
            assert not pricing._token_matches(shorter, longer), (
                f"{shorter!r} would shadow the more specific {longer!r}")


def test_unversioned_ids_still_use_the_bare_tier_rows():
    assert pricing.price_for("claude-opus-3").input == 15.0
    assert pricing.price_for("claude-sonnet-3-7").input == 3.0
    assert pricing.price_for("claude-haiku-3-5").input == 1.0


def test_price_match_reports_unpriced_models():
    assert pricing.price_match("claude-opus-5-5")[1] is True
    unknown, matched = pricing.price_match("totally-unknown-model-xyz")
    assert not matched and unknown.vendor == "unknown"
    assert pricing.price_match("")[1] is False
    assert pricing.price_match("gemini-3.5-flash")[1] is True  # dotted rows still match


def test_one_million_per_category_equals_the_sum_of_the_row():
    usage = {"input": 1_000_000, "cache_read": 1_000_000,
             "cache_write": 1_000_000, "output": 1_000_000}
    assert abs(pricing.cost_usd(usage, "claude-opus-5-5") - (4.0 + 0.20 + 5.0 + 20.0)) < 1e-9


def test_versioned_rows_precede_bare_tier_rows():
    rows = [r for r in pricing.load_table()["models"] if r["vendor"] == "anthropic"]
    bare = {"opus", "sonnet", "haiku"}
    first_bare = min(i for i, r in enumerate(rows) if r["match"] in bare)
    versioned = [i for i, r in enumerate(rows) if r["match"] not in bare]
    assert versioned and all(i < first_bare for i in versioned)


def test_no_row_is_shadowed_by_an_earlier_row():
    """A row whose id extends an earlier row's id (claude-opus-5-5 vs
    claude-opus-5) must come first, or the shorter row claims it."""
    rows = [r["match"] for r in pricing.load_table()["models"]]
    for i, shorter in enumerate(rows):
        for j, longer in enumerate(rows):
            if i < j and longer != shorter and pricing._token_matches(shorter, longer):
                pytest.fail(f"row {shorter!r} (#{i}) shadows later row {longer!r} (#{j})")


def test_every_row_is_sourced_and_complete():
    tbl = pricing.load_table()
    assert json.loads(pricing._shipped_data_path().read_text(encoding="utf-8"))["schema"] == pricing.SCHEMA
    for r in tbl["models"]:
        assert str(r.get("source", "")).startswith("http"), r["match"]
        for k in ("in", "out", "cache_write", "cache_read"):
            assert isinstance(r.get(k), (int, float)) and r[k] > 0, (r["match"], k)


_PRICING_URL = "https://platform.claude.com/docs/en/about-claude/pricing"


def test_haiku_5_5_carries_a_sourced_long_context_card():
    row = next(r for r in pricing.load_table()["models"] if r["match"] == "claude-haiku-5-5")
    lc = row["long_context"]
    assert lc == {
        "above_prompt_tokens": 100_000, "in": 0.50, "out": 2.50,
        "cache_write": 0.625, "cache_read": 0.05, "source": _PRICING_URL,
    }
    # cache reads are 0.1x input, 5-minute cache writes 1.25x input, on each card
    assert lc["cache_read"] == pytest.approx(0.1 * lc["in"])
    assert lc["cache_write"] == pytest.approx(1.25 * lc["in"])
    assert "NOT applied" not in row["note"] and "100K" in row["note"]
    p = pricing.price_for("claude-haiku-5-5")
    assert p.long_context is not None and p.long_context.above_prompt_tokens == 100_000
    # only that row has one
    assert [r["match"] for r in pricing.load_table()["models"] if "long_context" in r] == ["claude-haiku-5-5"]


def test_long_context_threshold_is_strictly_above_100k():
    p = pricing.price_for("claude-haiku-5-5")
    # prompt == 100000 exactly stays on the base card
    at = p.cost_usd_request(input_tokens=100_000, output_tokens=1_000)
    assert at == pytest.approx((100_000 * 0.10 + 1_000 * 0.50) / 1e6)
    # one more token flips the whole request (output included) to the long card
    over = p.cost_usd_request(input_tokens=100_001, output_tokens=1_000)
    assert over == pytest.approx((100_001 * 0.50 + 1_000 * 2.50) / 1e6)


def test_long_context_prompt_is_input_plus_cache_read_plus_cache_write():
    p = pricing.price_for("claude-haiku-5-5")
    base = p.cost_usd_request(input_tokens=10, cache_read_tokens=60_000, cache_write_tokens=39_990)
    assert base == pytest.approx((10 * 0.10 + 60_000 * 0.01 + 39_990 * 0.125) / 1e6)
    long_ = p.cost_usd_request(input_tokens=11, cache_read_tokens=60_000, cache_write_tokens=39_990)
    assert long_ == pytest.approx((11 * 0.50 + 60_000 * 0.05 + 39_990 * 0.625) / 1e6)
    # the module-level helper agrees
    assert pricing.cost_usd_request(
        {"input": 11, "cache_read": 60_000, "cache_write": 39_990}, "claude-haiku-5-5"
    ) == pytest.approx(long_)


def test_aggregate_cost_never_applies_the_long_card():
    huge = {"input": 5_000_000, "output": 100_000}
    assert pricing.cost_usd(huge, "claude-haiku-5-5") == pytest.approx(
        (5_000_000 * 0.10 + 100_000 * 0.50) / 1e6
    )
    caveat = pricing.price_for("claude-haiku-5-5").long_context_caveat()
    assert caveat == (
        "claude-haiku-5-5: long-context rate card not applied (request count unknown), "
        "aggregate usage rated at base rates: may be up to 5x low"
    )
    assert pricing.price_for("claude-sonnet-5-5").long_context_caveat() == ""


def test_rows_without_long_context_are_unchanged_per_request():
    p = pricing.price_for("claude-sonnet-5-5")
    assert p.long_context is None
    assert p.cost_usd_request(input_tokens=500_000, output_tokens=10) == p.cost_usd(
        input_tokens=500_000, output_tokens=10
    )


def test_malformed_long_context_card_keeps_base_rates():
    tbl = {"models": [{"match": "x-model", "vendor": "v", "tier": "t", "in": 1.0, "out": 2.0,
                       "cache_write": 1.0, "cache_read": 0.1, "source": "http://x",
                       "long_context": {"above_prompt_tokens": "lots"}}],
           "fallback": {"in": 3.0, "out": 15.0, "cache_write": 3.75, "cache_read": 0.3}}
    p, matched = pricing.price_match("x-model", table=tbl)
    assert matched and p.long_context is None
    assert p.long_context_malformed
    assert p.long_context_caveat() == "x-model: malformed long_context card ignored, base rates used"
    assert pricing.price_for("claude-sonnet-5-5").long_context_malformed is False


@pytest.mark.parametrize("field,bad", [
    ("in", int("9" * 400)),              # no float holds it: OverflowError
    ("above_prompt_tokens", float("inf")),  # int(inf): OverflowError
    ("out", float("nan")),
    ("cache_read", -0.05),
], ids=["400-digit-int", "infinite-threshold", "nan", "negative"])
def test_long_context_card_with_a_bad_rate_keeps_base_rates(field, bad):
    card = {"above_prompt_tokens": 100_000, "in": 0.5, "out": 2.5, "cache_write": 0.625,
            "cache_read": 0.05, field: bad}
    tbl = {"models": [{"match": "x-model", "in": 1.0, "out": 2.0, "cache_write": 1.0,
                       "cache_read": 0.1, "long_context": card}],
           "fallback": {"in": 3.0, "out": 15.0, "cache_write": 3.75, "cache_read": 0.3}}
    p, matched = pricing.price_match("x-model", table=tbl)
    assert matched and (p.input, p.long_context, p.long_context_malformed) == (1.0, None, True)
