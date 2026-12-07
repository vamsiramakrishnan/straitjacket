from __future__ import annotations

import json

import pytest

from ctx.usage import (
    parse_antigravity_sdk_json,
    parse_claude_json,
    parse_codex_jsonl,
    parse_host_output,
    summarize_usage,
)


def test_claude_json_prefers_provider_reported_cost(tmp_path):
    stdout = json.dumps(
        {
            "type": "result",
            "result": "done",
            "total_cost_usd": 0.1234,
            "usage": {
                "input_tokens": 100,
                "cache_read_input_tokens": 40,
                "cache_creation_input_tokens": 10,
                "output_tokens": 20,
            },
        }
    )
    text, usage = parse_claude_json(
        stdout, model="claude-sonnet-4.6", workspace_root=tmp_path
    )
    assert text == "done"
    assert usage is not None
    assert usage.total_tokens == 170
    assert usage.cost_usd == pytest.approx(0.1234)
    assert usage.cost_basis == "host_reported"


def test_codex_jsonl_makes_cached_input_disjoint_before_pricing(tmp_path):
    stdout = "\n".join(
        [
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "complete"},
                }
            ),
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {
                        "input_tokens": 1_000,
                        "cached_input_tokens": 600,
                        "output_tokens": 100,
                        "reasoning_output_tokens": 25,
                    },
                }
            ),
        ]
    )
    text, usage = parse_codex_jsonl(
        stdout, model="gpt-5.6-terra", workspace_root=tmp_path
    )
    assert text == "complete"
    assert usage is not None
    assert usage.input_tokens == 400
    assert usage.cache_read_tokens == 600
    assert usage.output_tokens == 125
    assert usage.total_tokens == 1_125
    assert usage.cost_usd is not None
    assert usage.cost_basis == "priced_tokens"


def test_antigravity_sdk_json_preserves_agent_text_and_prices_tokens(tmp_path):
    stdout = 'line one\nline two\n{"input_tokens": 90, "output_tokens": 10}'
    text, usage = parse_antigravity_sdk_json(
        stdout, model="gemini-3.6-flash", workspace_root=tmp_path
    )
    assert text == "line one\nline two"
    assert usage is not None and usage.total_tokens == 100
    assert usage.cost_usd is not None


def test_plain_output_is_never_scraped_for_usage():
    prose = "Used 999 input tokens and cost $12.34"
    text, usage = parse_host_output("antigravity", prose, model="gemini")
    assert text == prose
    assert usage is None


def test_usage_summary_distinguishes_partial_from_zero():
    _, measured = parse_claude_json(
        json.dumps({"result": "ok", "total_cost_usd": 0.0, "usage": {}}),
        model="claude-haiku-4.5",
    )
    summary = summarize_usage([measured, None])
    assert summary["status"] == "partial"
    assert summary["attempts_measured"] == 1
    assert summary["cost_usd"] == 0.0
    assert summary["cost_complete"] is False


def test_claude_stream_json_is_read_from_its_last_result_event(tmp_path):
    """With the orchestrator's idle beacon on, Claude runs with
    ``--output-format stream-json``: one line per event, the same result
    document last. The events are the beacon; the parser wants the doc."""
    lines = [
        json.dumps({"type": "system", "subtype": "init", "session_id": "s"}),
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}}),
        "not json at all",
        json.dumps({"type": "result", "result": "done", "num_turns": 7, "total_cost_usd": 0.5,
                    "usage": {"input_tokens": 100, "output_tokens": 20}}),
        "",
    ]
    text, usage = parse_claude_json("\n".join(lines), model="claude-sonnet-4.6", workspace_root=tmp_path)
    assert text == "done"
    assert usage is not None and usage.turns == 7 and usage.cost_usd == pytest.approx(0.5)
    # No result event: nothing is scraped from prose, as before.
    text, usage = parse_claude_json("\n".join(lines[:2]), model="claude-sonnet-4.6", workspace_root=tmp_path)
    assert usage is None and text == "\n".join(lines[:2])


def test_claude_partial_usage_without_host_cost_stays_unpriced(tmp_path) -> None:
    import json
    from ctx.usage import parse_claude_json, summarize_usage

    raw = json.dumps(
        {
            "type": "result",
            "result": "ok",
            "usage": {"input_tokens": 1200},
        }
    )
    _, usage = parse_claude_json(raw, model="claude-sonnet-5-5", workspace_root=tmp_path)
    assert usage is not None
    assert usage.input_tokens == 1200
    assert usage.output_tokens == 0
    assert usage.partial is True
    assert usage.unreported_fields == ("output_tokens",)
    assert usage.cost_usd is None
    assert usage.cost_basis == "partial_unpriced"
    assert "output_tokens" in usage.pricing_caveat
    as_d = usage.as_dict()
    assert as_d["partial"] is True
    assert as_d["unreported_fields"] == ["output_tokens"]

    summary = summarize_usage([usage])
    assert summary["status"] == "partial"
    assert summary["cost_usd"] is None
    assert summary["cost_complete"] is False
    assert summary["unreported_fields"] == ["output_tokens"]


def test_claude_zero_input_with_missing_output_and_empty_usage(tmp_path) -> None:
    import json
    from ctx.usage import parse_claude_json

    zero_inp_partial = json.dumps(
        {"type": "result", "result": "ok", "usage": {"input_tokens": 0}}
    )
    _, u_part = parse_claude_json(
        zero_inp_partial, model="claude-sonnet-5-5", workspace_root=tmp_path
    )
    assert u_part is not None
    assert u_part.partial is True
    assert u_part.cost_usd is None
    assert u_part.unreported_fields == ("output_tokens",)

    empty_usage = json.dumps({"type": "result", "result": "ok", "usage": {}})
    _, u_empty = parse_claude_json(
        empty_usage, model="claude-sonnet-5-5", workspace_root=tmp_path
    )
    assert u_empty is None


def test_optional_cache_and_turn_fields_do_not_mark_usage_partial(tmp_path) -> None:
    import json
    from ctx.usage import parse_claude_json, parse_codex_jsonl

    claude_raw = json.dumps(
        {
            "type": "result",
            "result": "ok",
            "usage": {"input_tokens": 1000, "output_tokens": 200},
        }
    )
    _, c_usage = parse_claude_json(
        claude_raw, model="claude-sonnet-5-5", workspace_root=tmp_path
    )
    assert c_usage is not None
    assert c_usage.partial is False
    assert c_usage.unreported_fields == ()
    assert c_usage.turns == 0
    assert c_usage.cost_usd is not None and c_usage.cost_usd > 0
    assert "partial" not in c_usage.as_dict()

    codex_raw = "\n".join(
        [
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500, "output_tokens": 100}}),
        ]
    )
    _, x_usage = parse_codex_jsonl(
        codex_raw, model="gpt-5.3-codex", workspace_root=tmp_path
    )
    assert x_usage is not None
    assert x_usage.partial is False
    assert x_usage.unreported_fields == ()
    assert x_usage.cost_usd is not None and x_usage.cost_usd > 0


def test_codex_antigravity_and_coerce_partial_usage(tmp_path) -> None:
    import json
    from ctx.usage import (
        coerce_usage,
        parse_antigravity_sdk_json,
        parse_codex_jsonl,
        summarize_usage,
    )

    codex_partial = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 400}})
    _, x_part = parse_codex_jsonl(
        codex_partial, model="gpt-5.3-codex", workspace_root=tmp_path
    )
    assert x_part is not None
    assert x_part.partial is True
    assert x_part.unreported_fields == ("output_tokens",)
    assert x_part.cost_usd is None

    ag_partial = "done\n" + json.dumps({"output_tokens": 250})
    _, ag_part = parse_antigravity_sdk_json(
        ag_partial, model="gemini-3.1-pro-preview", workspace_root=tmp_path
    )
    assert ag_part is not None
    assert ag_part.partial is True
    assert ag_part.unreported_fields == ("input_tokens",)
    assert ag_part.cost_usd is None

    coerced = coerce_usage({"input_tokens": 300})
    assert coerced is not None
    assert coerced.partial is True
    assert coerced.unreported_fields == ("output_tokens",)
    assert coerced.cost_usd is None

    summary = summarize_usage([x_part, ag_part])
    assert summary["status"] == "partial"
    assert summary["cost_usd"] is None
    assert summary["cost_complete"] is False
    assert summary["unreported_fields"] == ["input_tokens", "output_tokens"]


def test_corrupt_envelope_still_clamps_while_partial_usage_sets_cost_incomplete(tmp_path) -> None:
    import json
    from ctx import taskledger
    from ctx.usage import parse_claude_json

    corrupt_doc = json.dumps(
        {
            "type": "result",
            "result": "ok",
            "usage": {"input_tokens": float("inf"), "output_tokens": 10},
        }
    )
    _, clamped = parse_claude_json(corrupt_doc, model="claude-sonnet-5-5", workspace_root=tmp_path)
    assert clamped is not None
    assert clamped.partial is False
    assert clamped.input_tokens == 10**15
    assert clamped.cost_usd is not None

    partial_doc = json.dumps(
        {
            "type": "result",
            "result": "ok",
            "usage": {"input_tokens": 500},
        }
    )
    _, partial = parse_claude_json(partial_doc, model="claude-sonnet-5-5", workspace_root=tmp_path)
    assert partial is not None and partial.cost_usd is None
    rows = [
        taskledger.task_row(
            "t1",
            goal_ref="g1",
            nodes=[{"id": "n1", "goal": "check"}],
            budget_usd=1.0,
            task_kind="code",
            source="test",
        ),
        taskledger.handback_row(
            "t1",
            "n1",
            attempt=1,
            reason="done",
            failure_kind="",
            checkpoint=None,
            turns=partial.turns,
            cost_usd=partial.cost_usd,
            tokens=partial.total_tokens,
            exit_code=0,
            host="claude",
            model="claude-sonnet-5-5",
        ),
    ]
    state = taskledger.task_state(rows)
    assert state.nodes["n1"].cost_complete is False
