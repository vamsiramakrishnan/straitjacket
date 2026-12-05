"""Gate `prefix-break`: consecutive /messages bodies through RescueState extend each other.

Model-free. A 40-turn synthetic transcript is driven through
RescueState.maybe_rescue with pressure that crosses the threshold twice (turn 15
and turn 30). Between declared epoch boundaries every request must keep the
previous request's messages unchanged (evals/prefix_break.py, borrowed from fx's
prefixBreaks byte-extension check). Negative controls prove the checker bites.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from evals.prefix_break import canon_messages, prefix_breaks, raw_roundtrip_break

TURNS = 40
FIRST_CROSSING = 15
SECOND_CROSSING = 30


def _pct(turn: int) -> float:
    return 80.0 if turn in (FIRST_CROSSING, SECOND_CROSSING) else 20.0


def _messages(n_results: int, big_bytes: int = 3000) -> list[dict]:
    msgs: list[dict] = [{"role": "user", "content": "task"}]
    for i in range(n_results):
        msgs.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {}}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"t{i}",
             "content": f"result-{i}-" + "x" * big_bytes}]})
    return msgs


def _body(turn: int) -> bytes:
    msgs = _messages(turn)
    # Claude Code's compact separators plus a cache marker that moves to the newest message each turn.
    msgs[-1]["content"][-1]["cache_control"] = {"type": "ephemeral"}
    return json.dumps({"model": "claude-sonnet-5", "messages": msgs}, separators=(",", ":")).encode()


def _session(state_dir):
    """Drive the 40 turns; returns (inputs, outputs, per-turn rescue snapshots)."""
    from ctx.rescue import RescueState

    rs = RescueState(state_dir, threshold_pct=70, keep_recent=4, min_block_bytes=1024)
    inputs, outputs, snaps = [], [], []
    for turn in range(1, TURNS + 1):
        body = _body(turn)
        out, _n = rs.maybe_rescue(body, _pct(turn))
        inputs.append(body)
        outputs.append(out)
        snaps.append((set(rs._elide), set(rs._elide_tool_use),
                      dict(rs._result_notes), dict(rs._tool_use_notes)))
    return inputs, outputs, snaps


def _state_dir(tmp_path, name):
    # The standard wrap layout makes stubs cite workspace-relative paths, so two
    # runs in different tmp dirs stay byte-comparable.
    d = tmp_path / name / ".ctx-session-reads" / "proxy"
    d.mkdir(parents=True)
    return d


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    root = tmp_path_factory.mktemp("prefix-break")
    state = _state_dir(root, "a")
    return state, *_session(state)


def _first_rewritten(inputs, outputs) -> int:
    return next(i for i, (a, b) in enumerate(zip(inputs, outputs)) if a != b)


def _boundaries(inputs, outputs) -> set[int]:
    return {_first_rewritten(inputs, outputs), SECOND_CROSSING - 1}


def test_rescue_outputs_extend_each_other_between_declared_epochs(run):
    _state, inputs, outputs, _snaps = run
    bounds = _boundaries(inputs, outputs)
    assert bounds == {FIRST_CROSSING - 1, SECOND_CROSSING - 1}
    breaks = prefix_breaks(outputs, epoch_boundaries=bounds)
    assert [b for b in breaks if not b.get("declared")] == []
    # A declared break is reported, never omitted.
    assert sorted(b["request"] for b in breaks if b.get("declared")) == sorted(bounds)


def test_without_declaring_epochs_the_boundaries_are_the_only_breaks(run):
    _state, inputs, outputs, _snaps = run
    breaks = prefix_breaks(outputs)
    assert {b["request"] for b in breaks} == _boundaries(inputs, outputs)
    assert {b["reason"] for b in breaks} == {"mutated"}


def test_rewrite_stays_applied_after_pressure_drops(run):
    _state, inputs, outputs, _snaps = run
    first = _first_rewritten(inputs, outputs)
    for i in range(first, TURNS):
        assert "ctx rescue" in json.dumps(json.loads(outputs[i])["messages"][2]), i
        assert outputs[i] != inputs[i]
    # Before the first crossing nothing is touched.
    for i in range(first):
        assert outputs[i] == inputs[i]


def test_elide_sets_only_grow_and_frozen_notes_never_change(run):
    _state, _inputs, _outputs, snaps = run
    for (e0, u0, rn0, un0), (e1, u1, rn1, un1) in zip(snaps, snaps[1:]):
        assert e0 <= e1 and u0 <= u1
        for ordinal, note in rn0.items():
            assert rn1[ordinal] == note
        for ordinal, note in un0.items():
            assert un1[ordinal] == note
    assert snaps[-1][0], "the second epoch must have frozen something"
    assert len(snaps[SECOND_CROSSING - 1][0]) > len(snaps[FIRST_CROSSING - 1][0])


def test_first_rewritten_request_is_a_serialisation_boundary(run):
    _state, inputs, outputs, _snaps = run
    first = _first_rewritten(inputs, outputs)
    # Compact client JSON re-serialised by json.dumps: reported, not hidden.
    assert raw_roundtrip_break(inputs[first]) is True
    # Below threshold the body is returned byte-identical.
    assert outputs[0] == inputs[0]
    assert raw_roundtrip_break(outputs[first]) is False
    # Once rewritten, the proxy's own serialisation is stable, so raw bytes also
    # extend where the message prefix does (same separators, same ordering).
    assert canon_messages(outputs[first + 1])[: len(canon_messages(outputs[first]))] == canon_messages(outputs[first])


def test_restart_yields_identical_bytes(run):
    from ctx.rescue import RescueState

    state, inputs, outputs, _snaps = run
    rs2 = RescueState(state, threshold_pct=70, keep_recent=4, min_block_bytes=1024)
    out, _n = rs2.maybe_rescue(inputs[-1], 20.0)
    assert out == outputs[-1]


def test_two_runs_are_byte_identical(run, tmp_path):
    _state, _inputs, outputs, _snaps = run
    _i2, outputs2, _s2 = _session(_state_dir(tmp_path, "b"))

    def digest(outs):
        return hashlib.sha256(b"\n".join(outs)).hexdigest()

    assert digest(outputs) == digest(outputs2)


# ------------------------------------------------------------ negative controls
def _edit(body: bytes, fn) -> bytes:
    doc = json.loads(body)
    fn(doc["messages"])
    return json.dumps(doc, ensure_ascii=False).encode()


def test_control_mutated_stub_note_is_reported(run):
    _state, _inputs, outputs, _snaps = run
    prev, cur = outputs[20], outputs[21]
    assert prefix_breaks([prev, cur]) == []

    def mutate(msgs):
        msgs[2]["content"][0]["content"] += " drift"

    breaks = prefix_breaks([_edit(prev, mutate), cur])
    assert breaks == [{"request": 1, "message_index": 2, "reason": "mutated"}]


def test_control_reserialised_message_text_is_reported(run):
    """JSON embedded in a message string is cache-visible; envelope whitespace is not."""
    _state, _inputs, outputs, _snaps = run
    payload = {"a": 1, "b": [1, 2]}

    def compact(msgs):
        msgs[4]["content"][0]["content"] = json.dumps(payload, separators=(",", ":"))

    def spaced(msgs):
        msgs[4]["content"][0]["content"] = json.dumps(payload)

    breaks = prefix_breaks([_edit(outputs[20], compact), _edit(outputs[21], spaced)])
    assert breaks == [{"request": 1, "message_index": 4, "reason": "mutated"}]

    # Envelope-only separator changes are not cache-visible per message, so prefix_breaks cannot
    # see them (e.g. a whole-body json.dumps re-serialisation); raw_roundtrip_break is what reports them.
    respaced = json.dumps(json.loads(outputs[21]), separators=(",", ":"), ensure_ascii=False).encode()
    assert respaced != outputs[21]
    assert prefix_breaks([outputs[20], respaced]) == []
    assert raw_roundtrip_break(respaced) is True


def test_control_dropped_message_is_reported(run):
    _state, _inputs, outputs, _snaps = run
    prev, cur = outputs[21], outputs[21]

    shrunk = _edit(cur, lambda msgs: msgs.pop())
    n_cur = len(canon_messages(shrunk))
    assert prefix_breaks([prev, shrunk]) == [{"request": 1, "message_index": n_cur, "reason": "shrunk"}]

    # Dropping from the middle shifts everything after it: first difference is reported.
    gapped = _edit(cur, lambda msgs: msgs.pop(5))
    assert prefix_breaks([prev, gapped]) == [{"request": 1, "message_index": 5, "reason": "mutated"}]


def test_cache_control_marker_movement_is_not_a_break():
    a = json.dumps({"messages": [{"role": "user", "content": [
        {"type": "text", "text": "x", "cache_control": {"type": "ephemeral"}}]}]}).encode()
    b = json.dumps({"messages": [
        {"role": "user", "content": [{"type": "text", "text": "x"}]},
        {"role": "user", "content": [
            {"type": "text", "text": "y", "cache_control": {"type": "ephemeral"}}]}]}).encode()
    assert prefix_breaks([a, b]) == []
