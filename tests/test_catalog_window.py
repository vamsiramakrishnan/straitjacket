"""Acceptance: the per-model context window table in data/model-catalog.json.

``catalog.context_window_for`` resolves a model id to ``(limit, known)``. It is
fail-open: an unsourced model, an empty id or a malformed row yields the
assumed 200k with ``known=False`` and never raises. Every shipped window is
sourced, which ``lint_catalog`` enforces."""

import json

import pytest

from ctx import catalog


@pytest.mark.parametrize("model,long_ctx,expected", [
    ("claude-sonnet-5", False, (200_000, True)),
    ("claude-sonnet-5[1m]", False, (1_000_000, True)),
    ("claude-sonnet-5", True, (1_000_000, True)),
    ("claude-sonnet-5-20261101", False, (200_000, True)),
    ("anthropic/claude-sonnet-5.5", False, (200_000, True)),
    ("bedrock/claude-opus-5-5", False, (1_000_000, True)),
    ("claude-opus-5-5-20261101", False, (1_000_000, True)),
    ("claude-opus-4-6", False, (200_000, True)),
    ("claude-opus-4-6", True, (1_000_000, True)),
    ("claude-haiku-4-5", True, (200_000, True)),
    ("claude-haiku-5-5", False, (1_000_000, True)),
    ("claude-opus-55", False, (200_000, False)),   # `claude-opus-5` must not run into `55`
    ("mystery-model", False, (200_000, False)),
    ("", False, (200_000, False)),
])
def test_context_window_resolution(model, long_ctx, expected):
    assert catalog.context_window_for(model, long_context=long_ctx) == expected


def test_window_rows_do_not_shadow_speciality_lookups():
    # The window-only rows sit after the general rows, so routing metadata
    # for a versioned id still comes from the general `claude-opus` row.
    assert "plan" in catalog.specialities("claude-opus-5-5")
    assert catalog.latency_class("claude-haiku-5-5") == "fast"


def test_shipped_windows_are_sourced_and_ordered_specific_first():
    rows = [r for r in catalog.load_catalog()["models"] if "context_window" in r]
    assert rows and catalog.lint_catalog() == []
    matches = [r["match"] for r in rows]
    for i, shorter in enumerate(matches):
        for j, longer in enumerate(matches):
            if i < j and longer != shorter:
                assert not catalog._token_matches(shorter, longer), (
                    f"{shorter!r} would shadow the more specific {longer!r}")


def test_workspace_override_changes_the_window(tmp_path):
    (tmp_path / ".ctx-catalog.json").write_text(json.dumps({"models": [
        {"match": "claude-opus-5-5",
         "context_window": {"tokens": 500_000, "tokens_1m": None, "source": "local contract"}},
    ]}))
    assert catalog.context_window_for("claude-opus-5-5", tmp_path) == (500_000, True)
    assert catalog.context_window_for("claude-opus-5-5") == (1_000_000, True)
    # a new model the override adds is known too
    (tmp_path / ".ctx-catalog.json").write_text(json.dumps({"models": [
        {"match": "house-model", "context_window": {"tokens": 64_000, "source": "x"}},
    ]}))
    assert catalog.context_window_for("house-model", tmp_path) == (64_000, True)


@pytest.mark.parametrize("bad", [
    "not-an-object", {"tokens": "big"}, {"tokens": 0}, {"tokens": -5}, {"tokens": True}, {},
])
def test_malformed_context_window_falls_back_without_raising(tmp_path, bad):
    (tmp_path / ".ctx-catalog.json").write_text(json.dumps({"models": [
        {"match": "claude-opus-5-5", "context_window": bad},
    ]}))
    assert catalog.context_window_for("claude-opus-5-5", tmp_path) == (200_000, False)


def test_a_non_positive_1m_window_is_ignored_not_trusted():
    tbl = {"models": [{"match": "m", "context_window": {"tokens": 100, "tokens_1m": "huge", "source": "s"}}]}
    assert catalog.context_window_for("m[1m]", table=tbl) == (100, True)


def test_lint_flags_a_context_window_without_a_source_or_tokens():
    bad = {"models": [
        {"match": "a", "context_window": {"tokens": 200_000}},
        {"match": "b", "context_window": {"tokens": "200k", "source": "s"}},
        {"match": "c", "context_window": {"tokens": 1, "tokens_1m": 0, "source": "s"}},
        {"match": "d", "context_window": "1M"},
    ]}
    problems = catalog.lint_catalog(bad)
    assert len(problems) == 4
    for name in ("a:", "b:", "c:", "d:"):
        assert any(p.startswith(name) for p in problems), problems
    assert catalog.lint_catalog({"models": [
        {"match": "ok", "context_window": {"tokens": 1, "tokens_1m": None, "source": "s"}}]}) == []
