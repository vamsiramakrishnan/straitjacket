"""Rescue epochs frozen by block id, and the opt-in break-even trigger.

Covers:
- Id freezing: a frozen set elides only the blocks it was planned on, so a
  later session or a subagent in the same workspace never gets another
  conversation's stubs; duplicate ids are never frozen; the frozen sets are
  capped by dropping the oldest epochs; apply_elision selects by id.
- break_even_cut, the pure cost test: a change within the cache's 20-position
  lookback pays, one beyond it rewrites the whole conversation.
- RescueState(break_even=True): a shallow superseded Read is elided as soon
  as it is dead; a deep one is not while the cache is warm, and is once the
  cache's time to live (5 minutes or 1 hour) has passed; fullness at the
  ceiling opens the threshold plan whatever it costs.
- The prefix property under break-even epochs, last_epoch and the wire's
  rescue_epoch field, and the CLI wiring of --rescue-break-even.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

MODEL = "claude-sonnet-5-5"


def _tu(tid: str, name: str, inp: dict) -> dict:
    return {"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}


def _tr(tid: str, text: str, *, is_error: bool = False) -> dict:
    block: dict = {"type": "tool_result", "tool_use_id": tid, "content": text}
    if is_error:
        block["is_error"] = True
    return {"role": "user", "content": [block]}


def _bash_turn(tid: str, size: int = 300) -> list[dict]:
    return [_tu(tid, "Bash", {"command": f"echo {tid}"}), _tr(tid, f"out {tid} " + "o" * size)]


def _read_turn(tid: str, path: str, size: int = 4000) -> list[dict]:
    return [_tu(tid, "Read", {"file_path": path}), _tr(tid, f"# {path}\n" + "line = 1\n" * (size // 9))]


def _edit_turn(tid: str, path: str) -> list[dict]:
    return [
        _tu(tid, "Edit", {"file_path": path, "old_string": "line = 1", "new_string": "line = 2"}),
        _tr(tid, f"Edited {path}"),
    ]


def _body(messages: list[dict], *, ttl: str | None = "5m", model: str = MODEL) -> bytes:
    """A request as Claude Code sends it: a cache breakpoint on the last block."""
    msgs = json.loads(json.dumps(messages))
    if ttl is not None:
        cc: dict = {"type": "ephemeral"}
        if ttl == "1h":
            cc["ttl"] = "1h"
        last = msgs[-1]
        if isinstance(last.get("content"), str):
            last["content"] = [{"type": "text", "text": last["content"]}]
        last["content"][-1]["cache_control"] = cc
    return json.dumps({"model": model, "messages": msgs}).encode()


def _req_view(msgs: list[dict], body=None, rs=None):
    """The cache view of the request ``_body(msgs)`` (or ``body``) as the proxy
    sees it, and as ``rs`` sends it when given (its stubs)."""
    from ctx.rescue import _cache_view

    doc = json.loads(body if body is not None else _body(msgs))
    return _cache_view(doc, doc["messages"], rs._sent(doc["messages"]) if rs is not None else None)


def _stubbed(out: bytes) -> set[str]:
    """Ids of the blocks a rescued body carries as stubs."""
    ids = set()
    for m in json.loads(out)["messages"]:
        for b in m["content"] if isinstance(m.get("content"), list) else []:
            if b.get("type") == "tool_result" and "ctx rescue" in str(b.get("content")):
                ids.add(b["tool_use_id"])
            elif b.get("type") == "tool_use" and "ctx rescue" in json.dumps(b.get("input")):
                ids.add(b["id"])
    return ids


#: Seconds after which a proxy has run longer than any cache entry lives: it
#: has seen every request that may have written one still alive.
_SETTLED = 3700.0


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _replay(rs, steps, *, pct=10.0, ttl="5m", clock=None, gap=5.0):
    """Send each prefix of the transcript once, as a growing session does.
    ``steps`` is a list of message lists; request k holds steps[0..k]."""
    msgs: list[dict] = []
    out = None
    for step in steps:
        msgs = msgs + step
        if clock is not None:
            clock.t += gap
        out, _ = rs.maybe_rescue(_body(msgs, ttl=ttl), pct)
    return msgs, out


# ------------------------------------------------------------------ id freezing
def test_a_later_session_never_gets_an_earlier_sessions_stubs(tmp_path):
    """Frozen ordinals made session B's first results stubs because session A
    froze the same positions; ids are unique to a conversation."""
    from ctx.rescue import RescueState

    def session(tag: str, n: int) -> list[dict]:
        msgs = [{"role": "user", "content": f"task {tag}"}]
        for i in range(n):
            msgs += [_tu(f"{tag}{i}", "Bash", {"command": "x"}), _tr(f"{tag}{i}", tag * 4000)]
        return msgs

    state = tmp_path / "proxy"
    rs = RescueState(state, 70.0)
    _, n = rs.maybe_rescue(json.dumps({"messages": session("a", 10)}).encode(), 80.0)
    assert n == 4  # ten results, the six most recent kept
    rs.close()

    rs2 = RescueState(state, 70.0)  # a new session in the same workspace
    body = json.dumps({"messages": session("b", 10)}).encode()
    out, n2 = rs2.maybe_rescue(body, None)
    assert n2 == 0 and out == body
    out, n2 = rs2.maybe_rescue(body, 10.0)
    assert n2 == 0 and out == body


def test_a_subagents_requests_between_the_main_sessions_pass_through_untouched(tmp_path):
    from ctx.rescue import RescueState

    main = [{"role": "user", "content": "main task"}]
    for i in range(10):
        main += _bash_turn(f"m{i}", 3000)
    sub = [{"role": "user", "content": "subagent: find the config"}]
    for i in range(3):
        sub += _bash_turn(f"s{i}", 3000)

    rs = RescueState(tmp_path, 70.0)
    first, n = rs.maybe_rescue(json.dumps({"messages": main}).encode(), 80.0)
    assert n == 4
    sub_body = json.dumps({"messages": sub}).encode()
    out, n_sub = rs.maybe_rescue(sub_body, 10.0)
    assert n_sub == 0 and out == sub_body  # the main session's ids are not in it
    again, n_again = rs.maybe_rescue(json.dumps({"messages": main}).encode(), 10.0)
    assert n_again == 4 and again == first  # and its stubs are unchanged


def test_an_id_that_appears_twice_is_never_frozen(tmp_path):
    """Freezing a repeated id would elide every block that carries it."""
    from ctx.rescue import RescueState

    msgs = [{"role": "user", "content": "task"}]
    msgs += _bash_turn("dup", 3000) + _bash_turn("dup", 3000) + _bash_turn("solo", 3000)
    for i in range(7):
        msgs += _bash_turn(f"r{i}", 50)
    rs = RescueState(tmp_path, 70.0)
    out, n = rs.maybe_rescue(json.dumps({"messages": msgs}).encode(), 80.0)
    assert set(rs._elide_ids) == {"solo"}
    assert _stubbed(out) == {"solo"} and n == 1


def test_frozen_ids_are_capped_by_dropping_the_oldest_epochs(tmp_path, monkeypatch):
    from ctx import rescue
    from ctx.rescue import RescueState

    monkeypatch.setattr(rescue, "MAX_FROZEN_IDS", 3)
    rs = RescueState(tmp_path, 70.0)
    rs._freeze({"a0": "n-a0", "a1": None}, {})
    rs._freeze({"b0": "n-b0"}, {"tb0": "note"})
    rs._freeze({"c0": None, "c1": "n-c1"}, {})
    assert rs._elide_ids == {"b0": 2, "c0": 3, "c1": 3}
    assert "a0" not in rs._result_notes and rs._result_notes["b0"] == "n-b0"
    assert rs._elide_tool_use_ids == {"tb0": 2}
    assert rs._unsent == {2: {("r", "b0"): 0, ("u", "tb0"): 0}, 3: {("r", "c0"): 0, ("r", "c1"): 0}}
    saved = json.loads((tmp_path / "rescue.json").read_text())
    assert saved["elide_ids"] == {"b0": 2, "c0": 3, "c1": 3} and saved["epochs"] == 3
    rs.close()
    again = RescueState(tmp_path, 70.0)
    assert again._elide_ids == rs._elide_ids and again._result_notes == rs._result_notes


def test_apply_elision_selects_blocks_by_id_whatever_their_position(tmp_path):
    from ctx.rescue import apply_elision

    msgs = [
        _tr("x", "first " + "x" * 2000),
        _tu("e1", "Write", {"file_path": "a.py", "content": "w" * 3000}),
        _tr("y", "second " + "y" * 2000),
    ]
    out, n = apply_elision(
        msgs, set(), tmp_path,
        elide_ids={"y"}, elide_tool_use_ids={"e1"},
        result_notes_by_id={"y": "superseded_edit:a.py"},
    )
    assert n == 2
    assert out[0] == msgs[0]  # not selected
    assert "superseded by later edit to a.py" in out[2]["content"][0]["content"]
    assert "w" * 100 not in json.dumps(out[1])
    # An ordinal note given for the same block wins over the id note.
    out2, _ = apply_elision(
        msgs, {1}, tmp_path, elide_ids={"y"},
        result_notes={1: "resolved_failed:Edit:a.py"},
        result_notes_by_id={"y": "superseded_edit:a.py"},
    )
    assert "resolved failed Edit to a.py" in out2[2]["content"][0]["content"]
    assert "superseded" not in out2[2]["content"][0]["content"]


# --------------------------------------------------------- the pure cost test
def test_break_even_cut_shallow_change_pays_deep_change_does_not():
    from ctx.rescue import break_even_cut

    # 30 one-position messages of 100 tokens; message 27 holds 900 removable.
    tokens = [100] * 30
    tokens[27] = 1000
    cumpos = list(range(31))
    ends = [28]  # the previous request ended after message 27
    shallow = break_even_cut(tokens, cumpos, ends + [26], {27: 900}, ratio=25.0, horizon=10)
    assert shallow is not None and shallow[1] == 27
    # Same savings at message 2: no cached end at or before it lies within 20
    # positions of the request's end, so the whole conversation is rewritten.
    tokens2 = [100] * 30
    tokens2[2] = 1000
    assert break_even_cut(tokens2, cumpos, [28, 1], {2: 900}, ratio=25.0, horizon=10) is None
    # ... unless it is large enough to pay for that within the horizon.
    tokens3 = [100] * 30
    tokens3[2] = 80_000
    deep = break_even_cut(tokens3, cumpos, [28], {2: 79_000}, ratio=25.0, horizon=10)
    assert deep is not None and deep[1] == 2


def test_break_even_cut_is_free_when_nothing_is_cached_and_never_pays_for_nothing():
    from ctx.rescue import break_even_cut

    tokens = [100] * 40
    cumpos = list(range(41))
    # The only end is out of reach: every token is written with or without the epoch.
    got = break_even_cut(tokens, cumpos, [5], {10: 50}, ratio=50.0, horizon=1)
    assert got is not None and got[1] == 10
    assert break_even_cut(tokens, cumpos, [38], {}, ratio=25.0, horizon=50) is None
    assert break_even_cut(tokens, cumpos, [38], {37: 0}, ratio=25.0, horizon=50) is None


def test_break_even_cut_picks_the_cut_that_pays_most():
    from ctx.rescue import break_even_cut

    tokens = [100] * 30
    tokens[3] = 600
    tokens[26] = 2000
    cumpos = list(range(31))
    # Taking message 3 too would rewrite 23 messages for 500 more tokens a request.
    got = break_even_cut(tokens, cumpos, [28, 25], {3: 500, 26: 1900}, ratio=25.0, horizon=20)
    assert got is not None and got[1] == 26
    # With a long enough horizon the deeper cut pays more.
    got = break_even_cut(tokens, cumpos, [28, 25], {3: 500, 26: 1900}, ratio=25.0, horizon=5000)
    assert got is not None and got[1] == 3


# ------------------------------------------------------ the break-even trigger
def test_a_superseded_read_is_elided_as_soon_as_it_is_dead(tmp_path):
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 70.0, break_even=True, clock=_Clock())
    steps = [[{"role": "user", "content": "fix app.py"}]]
    steps += [_bash_turn(f"b{i}") for i in range(4)]
    steps += [_read_turn("r1", "src/app.py")]
    msgs, out = _replay(rs, steps)
    assert rs.last_epoch is None and _stubbed(out) == set()  # alive: nothing elided
    msgs = msgs + _edit_turn("e1", "src/app.py")
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert rs.last_epoch == "break_even"
    assert n == 1 and _stubbed(out) == {"r1"}
    assert "superseded by later edit to app.py" in json.dumps(json.loads(out)["messages"][-3])
    # Only dead content is a candidate below the threshold: the Bash results stay.
    assert rs._elide_ids.keys() == {"r1"}


def test_a_request_whose_archive_cannot_be_written_is_tracked_as_it_was_sent(tmp_path, monkeypatch):
    """The epoch's request goes out unchanged when its archive cannot be
    written (fail closed): it reads and writes the entries of its blocks as
    they are, which the tracker records, not the stubs it planned, which no
    request wrote. No stub of its epoch went out, so the epoch is undone: the
    next request whose archive is written prices it again."""
    import os

    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    steps = [[{"role": "user", "content": "fix app.py"}]]
    steps += [_bash_turn(f"b{i}") for i in range(4)]
    steps += [_read_turn("r1", "src/app.py")]
    msgs, _ = _replay(rs, steps, clock=clock)
    before = len(msgs)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    body = _body(msgs)
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).parent.name == "elided":
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    clock.t += 5
    out, n = rs.maybe_rescue(body, 10.0)
    assert out == body and n == 0 and rs.last_epoch is None
    assert not rs._elide_ids and rs._epochs == 0  # undone
    assert json.loads((tmp_path / "rescue.json").read_text())["epochs"] == 0
    (track,) = rs._convs.values()
    sent = _req_view(msgs)
    rs._elide_ids["r1"] = 1  # the plan's view, to tell it apart
    rs._snapshot()
    planned = _req_view(msgs, rs=rs)
    del rs._elide_ids["r1"]
    rs._snapshot()
    end = len(msgs)
    assert planned.chain[end] != sent.chain[end]
    # Its write is under what it sent; nothing is under the stubs.
    assert (end, sent.chain[end], sent.prefix) in track.entries
    assert not any(k[1] == planned.chain[k[0]] and k[0] > 0 and k[1] != sent.chain[k[0]] for k in track.entries)
    assert (end, sent.chain[end]) in track.seen and (end, planned.chain[end]) not in track.seen
    # It read the previous request's entry, which surely lives again.
    assert track.entries[(before, sent.chain[before], sent.prefix)].surely == clock.t
    # The next one plans the epoch again, and fails again: the proxy still
    # saw its transcript (as it came), so even a young proxy takes none of
    # its entries for ones it never saw.
    msgs = msgs + _bash_turn("b8")
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert out == _body(msgs) and n == 0 and not track.hidden and not rs._elide_ids

    monkeypatch.setattr(os, "replace", real_replace)  # the disk recovered
    msgs = msgs + _bash_turn("b9")
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 1 and _stubbed(out) == {"r1"} and not track.hidden and rs.last_epoch == "break_even"
    after = _req_view(msgs, rs=rs)
    assert (len(msgs), after.chain[len(msgs)], after.prefix) in track.entries


def test_a_block_whose_archive_cannot_be_written_alone_goes_as_it_is(tmp_path, monkeypatch):
    """With ``archive_errors``, apply_elision leaves only the blocks whose
    bytes could not be archived as they are, still stubs the others, and
    names the ids it stubbed; without it, it raises as before."""
    import hashlib
    import os

    from ctx.rescue import apply_elision

    msgs = [{"role": "user", "content": "go"}, *_read_turn("a", "src/a.py"), *_read_turn("b", "src/b.py", 5000)]
    bad = hashlib.sha256(msgs[2]["content"][0]["content"].encode()).hexdigest()
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).name.startswith(bad):
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        apply_elision(msgs, set(), tmp_path, elide_ids={"a", "b"})
    errors: list[OSError] = []
    stubbed: set[tuple[str, str]] = set()
    out, n = apply_elision(msgs, set(), tmp_path, elide_ids={"a", "b"}, archive_errors=errors, stubbed_out=stubbed)
    assert n == 1 and stubbed == {("r", "b")} and len(errors) == 1 and errors[0].errno == 28
    assert out[2] == msgs[2] and "ctx rescue" in out[4]["content"][0]["content"]
    assert not list((tmp_path / "elided").glob(".*.tmp"))  # no temp file left behind


def test_an_archive_failure_keeps_the_stubs_already_sent(tmp_path, monkeypatch):
    """The disk fills after an epoch was sent. The next epoch's request cannot
    archive its block: that block goes as it is, but the earlier epoch's
    stubs (archived) still go, so the request's prefix is the one the last
    request wrote, and it reads that entry instead of rebuilding the whole
    conversation. Its epoch is undone (none of its stubs went), the tracker
    records the request as sent, and the disk back, the epoch is priced
    again."""
    import os

    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    steps = [[{"role": "user", "content": "fix app.py"}], *(_bash_turn(f"b{i}") for i in range(4))]
    msgs, _ = _replay(rs, [*steps, _read_turn("r1", "src/app.py")], clock=clock)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 1 and _stubbed(out) == {"r1"} and rs._epochs == 1
    for step in (_bash_turn("b5"), _read_turn("r2", "src/app.py", 5000)):
        msgs = msgs + step
        clock.t += 5
        rs.maybe_rescue(_body(msgs), 10.0)
    before = len(msgs)
    msgs = msgs + _edit_turn("e2", "src/app.py")
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).parent.name == "elided":
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 1 and _stubbed(out) == {"r1"} and rs.last_epoch is None
    assert rs.last_stats["archive_errors"] == 1
    assert set(rs._elide_ids) == {"r1"} and rs._epochs == 1  # undone
    (track,) = rs._convs.values()
    sent = _req_view(msgs, rs=rs)  # r1 as a stub, r2 as it is
    end = len(msgs)
    assert (end, sent.chain[end], sent.prefix) in track.entries
    assert track.entries[(before, sent.chain[before], sent.prefix)].surely == clock.t

    monkeypatch.setattr(os, "replace", real_replace)
    msgs = msgs + _bash_turn("b9")
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 2 and _stubbed(out) == {"r1", "r2"} and rs.last_epoch == "break_even"


def _two_dead_reads(rs, clock):
    """A transcript whose next request (returned) makes two Reads dead at
    once, and the sha of the first one's bytes."""
    import hashlib

    steps = [[{"role": "user", "content": "fix app.py and lib.py"}], *(_bash_turn(f"b{i}") for i in range(4))]
    steps += [_read_turn("r2", "src/app.py", 5000), _read_turn("r3", "src/lib.py", 6000)]
    msgs, _ = _replay(rs, steps, clock=clock)
    msgs = msgs + _edit_turn("e2", "src/app.py") + _edit_turn("e3", "src/lib.py")
    (r2,) = (b for m in msgs if isinstance(m["content"], list) for b in m["content"] if b.get("tool_use_id") == "r2")
    return msgs, hashlib.sha256(r2["content"].encode()).hexdigest()


def test_the_epoch_a_request_opens_goes_all_or_nothing(tmp_path, monkeypatch):
    """One of the two blocks of the epoch a request opens cannot be archived:
    the other is not sent as a stub either, and the epoch is undone, so no
    request goes out with part of it (each later one would break the cache
    again as the rest arrived); the disk back, the next request prices it
    again and sends both."""
    import os

    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs, bad = _two_dead_reads(rs, clock)
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).name.startswith(bad):
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert out == _body(msgs) and n == 0 and rs.last_epoch is None
    assert not rs._elide_ids and rs._epochs == 0 and not rs._holding and not rs._unsent
    assert rs.last_stats["archive_errors"] == 1
    monkeypatch.setattr(os, "replace", real_replace)
    msgs = msgs + _bash_turn("b9")
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert _stubbed(out) == {"r2", "r3"} and rs.last_epoch == "break_even"


def test_an_epoch_another_request_holds_goes_whole_with_a_later_request(tmp_path, monkeypatch):
    """The same, while another request holding the epoch's ids is in flight:
    the epoch cannot be undone, and none of its stubs has gone out, so its
    request sends none of them, not the one it could archive (the rest
    would break the cache again when they came); the epoch stays frozen and
    goes whole with the other request, which archives both."""
    import os
    import threading

    import ctx.rescue as R
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs, bad = _two_dead_reads(rs, clock)
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).name.startswith(bad):
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    real = R.apply_elision
    opener = threading.current_thread()
    entered, go, results = threading.Event(), threading.Event(), []
    hook = {"peer": True}

    def apply(*args, **kwargs):
        if threading.current_thread() is not opener:
            entered.set()
            go.wait(10)
            return real(*args, **kwargs)
        if hook.pop("peer", False):
            peer = threading.Thread(target=lambda: results.append(rs.maybe_rescue(_body(msgs), 10.0)))
            peer.start()
            assert entered.wait(10)
            apply.peer = peer
        return real(*args, **kwargs)

    monkeypatch.setattr(R, "apply_elision", apply)
    monkeypatch.setattr(os, "replace", boom)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert out == _body(msgs) and n == 0 and rs.last_epoch == "break_even"
    assert rs.last_stats["archive_errors"] == 1
    assert {"r2", "r3"} <= set(rs._elide_ids) and rs._epochs == 1 and rs._sent_through == 0
    assert 1 in rs._unsent
    monkeypatch.setattr(os, "replace", real_replace)
    go.set()
    apply.peer.join(10)
    assert _stubbed(results[0][0]) == {"r2", "r3"} and not rs._holding
    assert rs._sent_through == 1 and not rs._unsent


def test_an_epoch_every_request_holding_it_took_out_is_undone_by_its_opener(tmp_path, monkeypatch):
    """The same, but the other request cannot archive r2 either. It takes
    the epoch's ids out of its body too, so it no longer holds the epoch:
    neither request goes with its stubs. The request that opened it, whose
    undo was refused while the other held it, tries again before it goes,
    and the epoch is undone; a later request prices it again."""
    import os
    import threading

    import ctx.rescue as R
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs, bad = _two_dead_reads(rs, clock)
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).name.startswith(bad):
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    real = R.apply_elision
    opener = threading.current_thread()
    entered, go, took_out, done = (threading.Event() for _ in range(4))
    results = []
    calls = {"opener": 0, "peer": 0}

    def apply(*args, **kwargs):
        if threading.current_thread() is not opener:
            calls["peer"] += 1
            if calls["peer"] == 1:
                entered.set()
                go.wait(10)
            else:
                took_out.set()  # its second pass: it has taken the ids out
                done.wait(10)  # and is still in flight when the opener goes
            return real(*args, **kwargs)
        calls["opener"] += 1
        if calls["opener"] == 1:
            peer = threading.Thread(target=lambda: results.append(rs.maybe_rescue(_body(msgs), 10.0)))
            peer.start()
            assert entered.wait(10)  # it holds the epoch
            apply.peer = peer
        else:
            go.set()
            assert took_out.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(R, "apply_elision", apply)
    monkeypatch.setattr(os, "replace", boom)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    done.set()
    assert out == _body(msgs) and n == 0 and rs.last_epoch is None
    assert rs.last_stats["archive_errors"] == 1
    assert rs._epochs == 0 and not ({"r2", "r3"} & set(rs._elide_ids)) and not rs._unsent
    apply.peer.join(10)
    assert results[0][1] == 0 and not rs._holding and rs._sent_through == 0
    monkeypatch.setattr(R, "apply_elision", real)
    monkeypatch.setattr(os, "replace", real_replace)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert _stubbed(out) == {"r2", "r3"} and rs.last_epoch == "break_even" and rs._epochs == 1



@pytest.mark.parametrize("raised", [OSError(5, "Input/output error"), RuntimeError("bug")])
def test_an_epoch_held_when_its_opener_goes_is_undone_when_the_holder_lets_go(tmp_path, monkeypatch, raised):
    """The other request of the transcript holds the epoch through the whole
    of its opener's request, which cannot archive r2 and goes with none of
    its stubs; then the holder goes as it came (its archive raised, or
    anything else did): once it lets go, no stub of the epoch can have gone
    out, and the epoch is undone there; a later request prices it again."""
    import os
    import threading

    import ctx.rescue as R
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs, bad = _two_dead_reads(rs, clock)
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).name.startswith(bad):
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    real = R.apply_elision
    opener = threading.current_thread()
    entered, go = threading.Event(), threading.Event()
    results = []

    def apply(*args, **kwargs):
        if threading.current_thread() is not opener:
            entered.set()  # it holds the epoch
            assert go.wait(10)
            raise raised
        if not hasattr(apply, "peer"):
            apply.peer = threading.Thread(target=lambda: results.append(rs.maybe_rescue(_body(msgs), 10.0)))
            apply.peer.start()
            assert entered.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(R, "apply_elision", apply)
    monkeypatch.setattr(os, "replace", boom)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert out == _body(msgs) and n == 0
    assert rs._epochs == 1 and rs._holding  # held: not undone yet
    go.set()
    apply.peer.join(10)
    assert results[0][1] == 0 and not rs._holding and rs._sent_through == 0
    assert rs._epochs == 0 and not ({"r2", "r3"} & set(rs._elide_ids)) and not rs._unsent
    monkeypatch.setattr(R, "apply_elision", real)
    monkeypatch.setattr(os, "replace", real_replace)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert _stubbed(out) == {"r2", "r3"} and rs.last_epoch == "break_even" and rs._epochs == 1


def _dead_reads_of(rs, clock, p: str) -> list[dict]:
    """Conversation ``p``'s transcript whose next request makes its two Reads
    dead at once (as _two_dead_reads, with ids and paths of its own)."""
    steps = [[{"role": "user", "content": f"fix app_{p}.py and lib_{p}.py"}], *(_bash_turn(f"{p}b{i}") for i in range(4))]
    steps += [_read_turn(f"{p}r2", f"src/app_{p}.py", 5000), _read_turn(f"{p}r3", f"src/lib_{p}.py", 6000)]
    msgs, _ = _replay(rs, steps, clock=clock)
    return msgs + _edit_turn(f"{p}e2", f"src/app_{p}.py") + _edit_turn(f"{p}e3", f"src/lib_{p}.py")


@pytest.mark.parametrize("finals", [("m", "q1"), ("q1", "m")])
def test_epochs_three_conversations_open_in_one_outage_are_all_undone(tmp_path, monkeypatch, finals):
    """Three conversations open epochs 1, 2 and 3 while nothing can be
    archived. Only the newest epoch can be undone, so each opener's undo is
    refused but the last's; whichever order the other two then go in, the
    epoch of the first is undone once the second's is, and the disk back,
    each is priced again at its own transcript."""
    import errno
    import os
    import threading

    import ctx.rescue as R
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    names = ("m", "q1", "q2")
    msgs = {p: _dead_reads_of(rs, clock, p) for p in names}
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).parent.name == "elided":
            raise OSError(errno.ENOSPC, "No space left on device")
        real_replace(src, dst)

    real = R.apply_elision
    ev = {(p, k): threading.Event() for p in names for k in ("in1", "go1", "in2", "go2")}
    calls = dict.fromkeys(names, 0)

    def apply(*args, **kwargs):
        p = threading.current_thread().name
        calls[p] += 1
        if calls[p] <= 2:
            ev[(p, f"in{calls[p]}")].set()
            assert ev[(p, f"go{calls[p]}")].wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(R, "apply_elision", apply)
    monkeypatch.setattr(os, "replace", boom)
    clock.t += 5
    res, threads = {}, {}
    for p in names:  # each opens its epoch and holds it
        threads[p] = threading.Thread(name=p, target=lambda p=p: res.__setitem__(p, rs.maybe_rescue(_body(msgs[p]), 10.0)))
        threads[p].start()
        assert ev[(p, "in1")].wait(10)
    assert rs._epochs == 3
    for p in names:  # each tries its undo, in the order they opened
        ev[(p, "go1")].set()
        assert ev[(p, "in2")].wait(10)
    assert rs._epochs == 2  # only the newest could go
    for p in ("q2", *finals):
        ev[(p, "go2")].set()
        threads[p].join(10)
    assert all(res[p][1] == 0 for p in names)
    assert rs._epochs == 0 and not rs._elide_ids and not rs._unsent and not rs._holding
    monkeypatch.setattr(R, "apply_elision", real)
    monkeypatch.setattr(os, "replace", real_replace)
    for p in names:
        clock.t += 5
        out, _ = rs.maybe_rescue(_body(msgs[p]), 10.0)
        assert _stubbed(out) == {f"{p}r2", f"{p}r3"} and rs.last_epoch == "break_even"
    assert rs._epochs == 3


def test_an_epoch_whose_later_epoch_went_out_is_no_longer_undone(tmp_path, monkeypatch):
    """Conversation m opens epoch 1, which it cannot archive; meanwhile q1
    opens epoch 2 and goes out with its stubs. Epoch 1 was not the newest
    when m went, and now every epoch up to one a request went out with may
    have gone out: it is no longer undone, and goes out, unpriced, with m's
    next request that archives it."""
    import errno
    import os
    import threading

    import ctx.rescue as R
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs = {p: _dead_reads_of(rs, clock, p) for p in ("m", "q1")}
    real_replace = os.replace
    outage = {"on": True}

    def boom(src, dst):
        if outage["on"] and threading.current_thread().name == "m" and Path(dst).parent.name == "elided":
            raise OSError(errno.ENOSPC, "No space left on device")
        real_replace(src, dst)

    real = R.apply_elision
    entered, go = threading.Event(), threading.Event()
    res = []

    def apply(*args, **kwargs):
        if threading.current_thread().name == "m" and not entered.is_set():
            entered.set()  # epoch 1 is open
            assert go.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(R, "apply_elision", apply)
    monkeypatch.setattr(os, "replace", boom)
    clock.t += 5
    m = threading.Thread(name="m", target=lambda: res.append(rs.maybe_rescue(_body(msgs["m"]), 10.0)))
    m.start()
    assert entered.wait(10)
    out, _ = rs.maybe_rescue(_body(msgs["q1"]), 10.0)
    assert _stubbed(out) == {"q1r2", "q1r3"} and rs._epochs == 2 and rs._sent_through == 2
    go.set()
    m.join(10)
    assert res[0][1] == 0 and rs._epochs == 2 and {"mr2", "mr3"} <= set(rs._elide_ids)
    assert not rs._undo_wanted and not rs._holding
    outage["on"] = False
    clock.t += 5
    out, _ = rs.maybe_rescue(_body(msgs["m"]), 10.0)
    assert _stubbed(out) == {"mr2", "mr3"} and rs.last_epoch is None

def _ten_bash_results() -> tuple[list[dict], str]:
    """A transcript whose four oldest Bash results (m0..m3) a threshold epoch
    elides, and the sha of m1's bytes."""
    import hashlib

    msgs = [{"role": "user", "content": "task"}]
    for i in range(10):
        msgs += _bash_turn(f"m{i}", 3000)
    (m1,) = (b for m in msgs if isinstance(m["content"], list) for b in m["content"] if b.get("tool_use_id") == "m1")
    return msgs, hashlib.sha256(m1["content"].encode()).hexdigest()


def test_a_threshold_epoch_goes_whole_or_not_at_all(tmp_path, monkeypatch):
    """The threshold trigger opens an epoch with no undo. When one of its
    blocks cannot be archived, none of its stubs goes (sent in parts, each
    part would break the cache again where it starts): it stays frozen, and
    goes whole with the first request that archives all of it."""
    import os

    from ctx.rescue import RescueState

    msgs, bad = _ten_bash_results()
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).name.startswith(bad):
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    rs = RescueState(tmp_path, 70.0)
    body = _body(msgs)
    out, n = rs.maybe_rescue(body, 80.0)
    assert out == body and n == 0 and rs.last_epoch == "threshold"
    assert rs.last_stats["archive_errors"] == 1
    ids = {f"m{i}" for i in range(4)}
    assert set(rs._elide_ids) == ids and rs._unsent == {1: {("r", t): 0 for t in ids}}
    out, n = rs.maybe_rescue(body, 10.0)  # the disk still full: still none of it
    assert out == body and n == 0 and rs._unsent
    monkeypatch.setattr(os, "replace", real_replace)
    out, n = rs.maybe_rescue(body, 10.0)
    assert n == 4 and _stubbed(out) == ids and not rs._unsent


def test_epochs_none_of_whose_stubs_has_gone_out_go_together(tmp_path, monkeypatch):
    """Two epochs no request has gone out with: one of the first one's
    blocks cannot be archived, so the second one's stubs do not go either
    (sent now, the first one's would break the cache again when they come);
    the disk back, both go with one request."""
    import os

    from ctx.rescue import RescueState

    msgs, bad = _ten_bash_results()
    rs = RescueState(tmp_path, 70.0)
    rs._freeze({"m0": None, "m1": None}, {})
    rs._freeze({"m2": None, "m3": None}, {})
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).name.startswith(bad):
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    body = _body(msgs)
    out, n = rs.maybe_rescue(body, 10.0)
    assert out == body and n == 0 and set(rs._unsent) == {1, 2}
    monkeypatch.setattr(os, "replace", real_replace)
    out, n = rs.maybe_rescue(body, 10.0)
    assert n == 4 and _stubbed(out) == {"m0", "m1", "m2", "m3"} and not rs._unsent


def _blob_of(tmp_path: Path, sha: str) -> Path:
    (path,) = (tmp_path / "elided").glob(f"{sha}.*")
    return path


def test_an_epoch_that_has_gone_out_keeps_its_stubs_when_a_block_cannot_be_archived(tmp_path, monkeypatch):
    """Once a request has gone out with an epoch's stubs, a later request
    that cannot archive one of its blocks (its blob lost, the disk full)
    sends that block as it is and keeps the other stubs: they are in the
    cache already."""
    import os

    from ctx.rescue import RescueState

    msgs, bad = _ten_bash_results()
    rs = RescueState(tmp_path, 70.0)
    _, n = rs.maybe_rescue(_body(msgs), 80.0)
    assert n == 4 and not rs._unsent
    _blob_of(tmp_path, bad).unlink()
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).name.startswith(bad):
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 3 and _stubbed(out) == {"m0", "m2", "m3"} and rs.last_stats["archive_errors"] == 1
    assert set(rs._elide_ids) == {"m0", "m1", "m2", "m3"}  # still frozen


def test_a_block_another_request_archived_meanwhile_goes_as_a_stub(tmp_path, monkeypatch):
    """A request cannot write the blob of a block of an epoch that has gone
    out, and another request (which went out with its stub) writes it
    meanwhile: the block goes as a stub, as it did with that request, not as
    it came."""
    import os

    import ctx.rescue as R
    from ctx.rescue import RescueState

    msgs, bad = _ten_bash_results()
    rs = RescueState(tmp_path, 70.0)
    _, n = rs.maybe_rescue(_body(msgs), 80.0)
    assert n == 4
    blob = _blob_of(tmp_path, bad)
    raw = blob.read_bytes()
    blob.unlink()
    real_replace, real_apply = os.replace, R.apply_elision

    def boom(src, dst):
        if Path(dst).name.startswith(bad):
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    def apply(*args, **kwargs):
        got = real_apply(*args, **kwargs)
        if not blob.exists():
            blob.write_bytes(raw)  # the other request's copy lands
        return got

    monkeypatch.setattr(os, "replace", boom)
    monkeypatch.setattr(R, "apply_elision", apply)
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 4 and _stubbed(out) == {"m0", "m1", "m2", "m3"}


def test_a_block_that_fails_only_on_the_second_pass_still_holds_unsent_epochs_back(tmp_path, monkeypatch):
    """Epoch 1 has gone out, epoch 2 (m2, m3) has not. The first pass cannot
    archive m1 (epoch 1's), so the request tries again; by then m2's blob,
    written on the first pass, is gone and cannot be written again. Epoch 2's
    stubs still go together or not at all: m3 does not go without m2."""
    import hashlib
    import os

    import ctx.rescue as R
    from ctx.rescue import RescueState

    msgs, bad = _ten_bash_results()
    (m2,) = (b for m in msgs if isinstance(m["content"], list) for b in m["content"] if b.get("tool_use_id") == "m2")
    bad2 = hashlib.sha256(m2["content"].encode()).hexdigest()
    rs = RescueState(tmp_path, 70.0)
    rs._freeze({"m0": None, "m1": None}, {})
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert _stubbed(out) == {"m0", "m1"} and not rs._unsent
    rs._freeze({"m2": None, "m3": None}, {})
    _blob_of(tmp_path, bad).unlink()
    real_replace, real_apply = os.replace, R.apply_elision
    full = {bad}

    def boom(src, dst):
        if any(Path(dst).name.startswith(sha) for sha in full):
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    def apply(*args, **kwargs):
        got = real_apply(*args, **kwargs)
        if bad2 not in full:
            _blob_of(tmp_path, bad2).unlink()  # lost after the first pass wrote it
            full.add(bad2)
        return got

    monkeypatch.setattr(os, "replace", boom)
    monkeypatch.setattr(R, "apply_elision", apply)
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert _stubbed(out) == {"m0"} and n == 1 and set(rs._unsent) == {2}


@pytest.mark.parametrize("how", ["written-meanwhile", "written-again"])
def test_a_blob_the_second_pass_finds_or_writes_is_no_archive_failure(tmp_path, monkeypatch, how):
    """Epoch 1 has gone out and m1's blob is lost. The first pass cannot
    write it again; the second finds it there (another request wrote it
    meanwhile) or writes it (the disk has room again). Every block goes as
    its stub and none as it came, so no archive failure is reported and the
    response's fullness is recorded."""
    import os

    import ctx.rescue as R
    from ctx.rescue import RescueState

    msgs, bad = _ten_bash_results()
    rs = RescueState(tmp_path, 70.0)
    rs._freeze({"m0": None, "m1": None}, {})
    out, n = rs.maybe_rescue(_body(msgs), None)
    assert _stubbed(out) == {"m0", "m1"} and not rs._unsent
    rs.note_budget_pct(60.0)
    blob = _blob_of(tmp_path, bad)
    kept = blob.read_bytes()
    blob.unlink()
    real_replace, real_apply = os.replace, R.apply_elision
    fails = [1 if how == "written-again" else 10]

    def boom(src, dst):
        if Path(dst).name.startswith(bad) and fails[0]:
            fails[0] -= 1
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    def apply(*args, **kwargs):
        got = real_apply(*args, **kwargs)
        if how == "written-meanwhile" and not blob.exists():
            blob.write_bytes(kept)  # after this request's write failed and its recheck
        return got

    monkeypatch.setattr(os, "replace", boom)
    monkeypatch.setattr(R, "apply_elision", apply)
    out, n = rs.maybe_rescue(_body(msgs + _bash_turn("x1")), None)
    assert _stubbed(out) == {"m0", "m1"} and n == 2 and blob.read_bytes() == kept
    assert "archive_errors" not in rs.last_stats and rs.degraded_reason is None
    rs.note_budget_pct(75.0)
    assert rs._convs[rs._tls.key].pct == 75.0


def test_a_body_sent_whole_because_the_archive_raised_reports_the_failure(tmp_path, monkeypatch):
    """Epoch 1 has gone out. The next request's archive raises before any
    blob is written, so its body goes as it came: the failure is reported
    once, and the response's fullness, that of blocks sent as they came, is
    not recorded."""
    import ctx.rescue as R
    from ctx.rescue import RescueState

    msgs, _ = _ten_bash_results()
    rs = RescueState(tmp_path, 70.0)
    rs._freeze({"m0": None, "m1": None}, {})
    out, n = rs.maybe_rescue(_body(msgs), None)
    assert _stubbed(out) == {"m0", "m1"} and n == 2
    rs.note_budget_pct(60.0)

    def apply(*args, **kwargs):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(R, "apply_elision", apply)
    body = _body(msgs + _bash_turn("x1"))
    out, n = rs.maybe_rescue(body, None)
    assert json.loads(out) == json.loads(body) and n == 0
    assert rs.last_stats["archive_errors"] == 1
    assert rs.degraded_reason == "rescue_archive_write_failed"
    rs.note_budget_pct(75.0)
    assert rs._convs[rs._tls.key].pct == 60.0


def test_an_undone_epoch_lets_an_older_unsent_epoch_whose_blocks_archive_go(tmp_path, monkeypatch):
    """An older epoch no request has gone out with (big), and a request that
    opens another (r2, r3) whose r2 cannot be archived, so it is undone. The
    older epoch's blocks archive, so its stub goes with this request, and it
    has gone out: the undone epoch's entries do not hold it back."""
    import hashlib
    import os

    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    steps = [
        [{"role": "user", "content": "fix app.py and lib.py"}],
        _bash_turn("big", 8000),
        *(_bash_turn(f"b{i}") for i in range(4)),
        _read_turn("r2", "src/app.py", 5000),
        _read_turn("r3", "src/lib.py", 6000),
    ]
    msgs, _ = _replay(rs, steps, clock=clock)
    msgs = msgs + _edit_turn("e2", "src/app.py") + _edit_turn("e3", "src/lib.py")
    (r2,) = (b for m in msgs if isinstance(m["content"], list) for b in m["content"] if b.get("tool_use_id") == "r2")
    bad = hashlib.sha256(r2["content"].encode()).hexdigest()
    rs._freeze({"big": None}, {})
    assert set(rs._unsent) == {rs._epochs}
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).name.startswith(bad):
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert rs.last_epoch is None  # the epoch it opened was undone
    assert _stubbed(out) == {"big"} and n == 1 and not rs._unsent


def test_an_unsent_epoch_takes_an_id_it_froze_again_only_where_its_entry_is_the_one_used(tmp_path, monkeypatch):
    """Epoch 1 froze r1 (its edit e1 as evidence) and went out; epoch 2 froze
    r1 again for a branch without e1 (a later entry, evidence zz) and y with
    it, and cannot archive y. On the branch holding e1, r1 goes as the stub
    epoch 1 sent; on the branch holding zz, r1 is epoch 2's and goes as it
    came, as y does, until both can go."""
    import hashlib
    import os

    from ctx.rescue import RescueState

    head = [{"role": "user", "content": "fix app.py"}, *_read_turn("r1", "src/app.py", 20000)]
    tail = _bash_turn("y", 6000) + [m for i in range(4) for m in _bash_turn(f"b{i}")]
    first = head + _edit_turn("e1", "src/app.py") + tail
    other = head + _edit_turn("zz", "src/app.py") + tail
    (y,) = (b for m in tail if isinstance(m["content"], list) for b in m["content"] if b.get("tool_use_id") == "y")
    bad = hashlib.sha256(y["content"].encode()).hexdigest()
    rs = RescueState(tmp_path, 70.0)
    rs._freeze({"r1": None}, {}, {("r", "r1"): "e1"})
    out, n = rs.maybe_rescue(_body(first), 10.0)
    assert _stubbed(out) == {"r1"} and not rs._unsent
    rs._freeze({"r1": None, "y": None}, {}, {("r", "r1"): "zz"})
    assert rs._result_alts == {"r1": [(None, "zz")]} and rs._unsent == {2: {("r", "r1"): 1, ("r", "y"): 0}}
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).name.startswith(bad):
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    kept, n = rs.maybe_rescue(_body(first), 10.0)
    assert kept == out and n == 1
    came, n = rs.maybe_rescue(_body(other), 10.0)
    assert came == _body(other) and n == 0 and rs._unsent
    monkeypatch.setattr(os, "replace", real_replace)
    both, n = rs.maybe_rescue(_body(other), 10.0)
    assert n == 2 and _stubbed(both) == {"r1", "y"} and not rs._unsent


def test_pruning_keeps_each_unsent_epochs_entries_for_the_ids_it_keeps(tmp_path, monkeypatch):
    """Pruning drops ids, not entries: an id two unsent epochs froze (the
    second under a later entry) stays in both, each with its own entry."""
    import ctx.rescue as R
    from ctx.rescue import RescueState

    monkeypatch.setattr(R, "MAX_FROZEN_IDS", 3)
    rs = RescueState(tmp_path, 70.0)
    rs._freeze({"a0": None}, {}, {("r", "a0"): "e1"})
    rs._freeze({"a0": None, "x": None}, {}, {("r", "a0"): "zz"})
    rs._freeze({"c0": None, "c1": None}, {})
    assert rs._elide_ids == {"a0": 2, "c0": 3, "c1": 3}  # x pruned
    assert rs._unsent == {1: {("r", "a0"): 0}, 2: {("r", "a0"): 1}, 3: {("r", "c0"): 0, ("r", "c1"): 0}}


@pytest.mark.parametrize("landed", [True, False])
def test_a_blob_whose_rename_fails_after_its_bytes_landed_is_archived(tmp_path, monkeypatch, landed):
    """A blob is named by its content: when another request put the same
    bytes at its name before this one's rename failed, the block is archived
    and goes as a stub. A file there with other bytes (a torn copy) is not."""
    import hashlib
    import os

    from ctx.rescue import apply_elision

    msgs = [{"role": "user", "content": "go"}, *_read_turn("a", "src/a.py"), *_read_turn("b", "src/b.py", 5000)]
    text = msgs[2]["content"][0]["content"]
    bad = hashlib.sha256(text.encode()).hexdigest()
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).name.startswith(bad):
            Path(dst).write_bytes(text.encode() if landed else text.encode()[:100])
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    errors: list[OSError] = []
    stubbed: set[tuple[str, str]] = set()
    out, n = apply_elision(msgs, set(), tmp_path, elide_ids={"a", "b"}, archive_errors=errors, stubbed_out=stubbed)
    if landed:
        assert n == 2 and stubbed == {("r", "a"), ("r", "b")} and not errors
    else:
        assert n == 1 and stubbed == {("r", "b")} and len(errors) == 1 and out[2] == msgs[2]
    assert not list((tmp_path / "elided").glob(".*.tmp"))


@pytest.mark.parametrize("other", ["sent", "in_flight"])
def test_an_epoch_whose_stubs_another_request_may_send_stays_frozen(tmp_path, monkeypatch, other):
    """The request that opened an epoch cannot write its archive, but another
    took the frozen view with it meanwhile: that one went out with the stubs,
    or may yet. The epoch is not undone (the stubs it sent stay byte-identical
    on later requests)."""
    import threading

    import ctx.rescue as R
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    steps = [[{"role": "user", "content": "fix app.py"}], *(_bash_turn(f"b{i}") for i in range(4))]
    msgs, _ = _replay(rs, [*steps, _read_turn("r1", "src/app.py")], clock=clock)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    real = R.apply_elision
    opener = threading.current_thread()
    go, results = threading.Event(), []

    def apply(*args, **kwargs):
        if threading.current_thread() is not opener:
            if other == "in_flight":
                go.wait(10)
            return real(*args, **kwargs)
        # The same transcript, sent again (a retry) while this one is archived.
        peer = threading.Thread(target=lambda: results.append(rs.maybe_rescue(_body(msgs), 10.0)))
        peer.start()
        if other == "sent":
            peer.join(10)
            assert results and results[0][1] == 1
        else:
            # This request holds epoch 1 too: wait for the other one's hold.
            while rs._holding.get(1, 0) < 2:
                threading.Event().wait(0.001)
        apply.peer = peer
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(R, "apply_elision", apply)
    clock.t += 5
    _, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 0 and rs.last_epoch == "break_even"
    assert "r1" in rs._elide_ids and rs._epochs == 1  # still frozen
    go.set()
    apply.peer.join(10)
    assert results[0][1] == 1 and _stubbed(results[0][0]) == {"r1"}
    assert not rs._holding


@pytest.mark.parametrize("peer", ["other_conversation", "no_frozen_id"])
@pytest.mark.parametrize("other", ["sent", "in_flight"])
def test_an_epoch_is_undone_though_requests_that_cannot_carry_its_stubs_took_the_view(
    tmp_path, monkeypatch, peer, other
):
    """Only a request whose transcript holds one of the epoch's ids can go
    out with its stubs. Another conversation's request, which goes with its
    own older stub, or one holding no frozen id (a title call), sent or still
    in flight while the epoch's archive fails, leaves the epoch to be undone,
    and the next request prices it again."""
    import threading

    import ctx.rescue as R
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    # Conversation B's dead Read q1 is frozen (and archived) first.
    b_steps = [[{"role": "user", "content": "fix lib.py"}], *(_bash_turn(f"qb{i}") for i in range(4))]
    b_msgs, _ = _replay(rs, [*b_steps, _read_turn("q1", "src/lib.py")], clock=clock)
    b_msgs = b_msgs + _edit_turn("qe", "src/lib.py")
    clock.t += 5
    _, n = rs.maybe_rescue(_body(b_msgs), 10.0)
    assert n == 1 and rs._epochs == 1
    steps = [[{"role": "user", "content": "fix app.py"}], *(_bash_turn(f"b{i}") for i in range(4))]
    msgs, _ = _replay(rs, [*steps, _read_turn("r1", "src/app.py")], clock=clock)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    peer_msgs = b_msgs + _bash_turn("qb9") if peer == "other_conversation" else [
        {"role": "user", "content": "Write a title for this conversation."}
    ]
    real = R.apply_elision
    opener = threading.current_thread()
    hook = {"fail": True}
    entered, go, results = threading.Event(), threading.Event(), []

    def apply(*args, **kwargs):
        if threading.current_thread() is not opener:
            entered.set()
            if other == "in_flight":
                go.wait(10)
            return real(*args, **kwargs)
        if not hook.pop("fail", False):
            return real(*args, **kwargs)
        peer_thread = threading.Thread(target=lambda: results.append(rs.maybe_rescue(_body(peer_msgs), 10.0)))
        peer_thread.start()
        if other == "sent":
            peer_thread.join(10)
            assert results
        else:
            assert entered.wait(10)
        apply.peer = peer_thread
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(R, "apply_elision", apply)
    clock.t += 5
    _, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 0 and rs.last_epoch is None
    assert "r1" not in rs._elide_ids and "q1" in rs._elide_ids and rs._epochs == 1  # undone
    go.set()
    apply.peer.join(10)
    out, n = results[0]
    assert (n, _stubbed(out)) == ((1, {"q1"}) if peer == "other_conversation" else (0, set()))
    assert not rs._holding
    # The disk recovered: the next request prices the epoch again.
    msgs = msgs + _bash_turn("b9")
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 1 and _stubbed(out) == {"r1"} and rs.last_epoch == "break_even"


def test_a_pruning_epoch_whose_archive_fails_stays_frozen(tmp_path, monkeypatch):
    """An epoch that dropped older ids to stay under the cap keeps no record
    of them to put back: when its archive cannot be written it stays frozen,
    the dropped ids still dropped."""
    import ctx.rescue as R
    from ctx.rescue import RescueState

    monkeypatch.setattr(R, "MAX_FROZEN_IDS", 1)
    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    steps = [[{"role": "user", "content": "fix app.py"}], *(_bash_turn(f"b{i}") for i in range(4))]
    msgs, _ = _replay(rs, [*steps, _read_turn("r1", "src/app.py")], clock=clock)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 1 and _stubbed(out) == {"r1"} and rs._epochs == 1
    msgs = msgs + _read_turn("r2", "src/app.py")
    clock.t += 5
    rs.maybe_rescue(_body(msgs), 10.0)
    msgs = msgs + _edit_turn("e2", "src/app.py")

    def boom(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(R, "apply_elision", boom)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert out == _body(msgs) and n == 0
    assert rs._epochs == 2 and set(rs._elide_ids) == {"r2"} and rs.last_epoch == "break_even"


def test_a_response_to_a_request_whose_archive_failed_sets_no_fullness(tmp_path, monkeypatch):
    """A request whose archive cannot be written goes out with that block as
    it came, so its response's fullness is not that of the stubs the
    conversation's next request goes with: it is not recorded, and the next
    request (the disk back) is not taken to be at the ceiling."""
    import os

    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    steps = [[{"role": "user", "content": "fix app.py"}]]
    steps += [_bash_turn(f"b{i}", size=3000) for i in range(8)]
    steps += [_read_turn("r1", "src/app.py")]
    msgs, _ = _replay(rs, steps, clock=clock)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 5
    rs.maybe_rescue(_body(msgs), None)
    rs.note_budget_pct(20.0)
    assert set(rs._elide_ids) == {"r1"}
    msgs = msgs + _read_turn("r2", "src/app.py", size=5000)  # other bytes: a new archive
    clock.t += 5
    rs.maybe_rescue(_body(msgs), None)
    rs.note_budget_pct(21.0)
    msgs = msgs + _edit_turn("e2", "src/app.py")
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).parent.name == "elided":
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), None)
    assert n == 1 and _stubbed(out) == {"r1"}  # r2 as it came
    rs.note_budget_pct(90.0)  # past the ceiling
    (track,) = rs._convs.values()
    monkeypatch.setattr(os, "replace", real_replace)
    msgs = msgs + _bash_turn("b9")
    assert track.pct_for(msgs) == 21.0  # the last measured with its stubs
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), None)
    assert rs.last_epoch != "ceiling"
    assert _stubbed(out) <= {"r1", "r2"} and not any(t.startswith("b") for t in rs._elide_ids)


def test_an_undone_epoch_puts_back_what_it_froze_over():
    """Undoing an epoch restores the frozen sets as the epoch before left
    them, the later entry an id frozen before gained included."""
    import copy

    from ctx.rescue import RescueState

    def state(rs):
        return copy.deepcopy((rs._elide_ids, rs._elide_tool_use_ids, rs._result_notes, rs._tool_use_notes,
                              rs._result_evidence, rs._tool_use_evidence, rs._result_alts, rs._tool_use_alts,
                              rs._epochs, rs._frozen_view))

    import tempfile

    rs = RescueState(Path(tempfile.mkdtemp()), 70.0, break_even=True)
    rs._freeze({"a": "note a", "b": None}, {"u": "note u"}, {("r", "a"): "proof a"})
    before = state(rs)
    undo = rs._freeze({"a": "note a2", "c": "note c"}, {"u": None, "v": "note v"}, {("r", "c"): "proof c"})
    assert rs._result_alts == {"a": [("note a2", None)]} and rs._epochs == 2
    assert rs._unfreeze(2, undo)
    assert state(rs) == before
    # Only the newest epoch, and only one none of whose stubs can have gone out.
    undo = rs._freeze({"d": None}, {}, {})
    assert not rs._unfreeze(1, None) and not rs._unfreeze(3, undo)
    rs._sent_through = 2
    assert not rs._unfreeze(2, undo)
    # Nor one that pruned older ids (it kept none of them to put back).
    rs._sent_through = 0
    kept = state(rs)
    assert not rs._unfreeze(2, None) and state(rs) == kept


def test_a_track_whose_request_is_in_flight_is_never_dropped_to_make_room(tmp_path, monkeypatch):
    """A request is recorded once its body is known (after apply_elision):
    until then its track, new or quiet, shows no entry that may live. A
    request of another conversation that needs room meanwhile drops some
    other track, never that one, so what the request writes is tracked under
    its key, and its conversation's next request finds it warm."""
    import threading

    import ctx.rescue as R
    from ctx.rescue import _MAX_TRACKED_CONVERSATIONS, RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    # Something frozen elsewhere, so every request runs apply_elision.
    steps = [[{"role": "user", "content": "fix x.py"}], *(_bash_turn(f"xb{i}") for i in range(4))]
    msgs, _ = _replay(rs, [*steps, _read_turn("x1", "src/x.py")], ttl="1h", clock=clock)
    clock.t += 5
    rs.maybe_rescue(_body(msgs + _edit_turn("xe", "src/x.py"), ttl="1h"), 10.0)
    assert "x1" in rs._elide_ids
    clock.t += _SETTLED
    for i in range(_MAX_TRACKED_CONVERSATIONS - 2):  # live helper calls and subagents
        rs.maybe_rescue(_body([{"role": "user", "content": f"subagent {i}"}], ttl="1h"), 10.0)
    clock.t += 1
    rs.maybe_rescue(_body(msgs + _edit_turn("xe", "src/x.py") + _bash_turn("xb9"), ttl="1h"), 10.0)
    assert len(rs._convs) == _MAX_TRACKED_CONVERSATIONS - 1

    real = R.apply_elision
    hook = {"armed": True}

    def apply(*args, **kwargs):
        if hook.pop("armed", False):
            # A new conversation's first request while C's is in flight.
            other = threading.Thread(
                target=rs.maybe_rescue, args=(_body([{"role": "user", "content": "subagent D"}], ttl="1h"), 10.0)
            )
            other.start()
            other.join()
        return real(*args, **kwargs)

    monkeypatch.setattr(R, "apply_elision", apply)
    c = [{"role": "user", "content": "main task"}, *_bash_turn("c1")]
    key = rs._conversation_key({"model": MODEL}, c)
    clock.t += 1
    rs.maybe_rescue(_body(c, ttl="1h"), 10.0)
    assert "armed" not in hook and len(rs._convs) == _MAX_TRACKED_CONVERSATIONS
    track = rs._convs[key]
    view = _req_view(c, _body(c, ttl="1h"))
    assert (len(c), view.chain[len(c)], view.prefix) in track.entries and track.inflight == 0
    assert key not in rs._lost and key not in rs._evicted
    assert track.until() is not None and track.until() > clock.t


def test_a_request_none_of_whose_blocks_is_frozen_is_scanned_once(tmp_path, monkeypatch):
    """Once anything is frozen, a request none of whose blocks the frozen
    sets stub (a subagent, a helper call) goes out as it comes: the view the
    plan took of it is the one recorded, not taken again as sent."""
    import ctx.rescue as R
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    steps = [[{"role": "user", "content": "fix x.py"}], *(_bash_turn(f"xb{i}") for i in range(4))]
    msgs, _ = _replay(rs, [*steps, _read_turn("x1", "src/x.py")], clock=clock)
    clock.t += 5
    rs.maybe_rescue(_body(msgs + _edit_turn("xe", "src/x.py")), 10.0)
    assert "x1" in rs._elide_ids
    calls = []
    real = R._cache_view

    def counted(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(R, "_cache_view", counted)
    other = [{"role": "user", "content": "a subagent"}, *_bash_turn("s1"), *_bash_turn("s2")]
    for k in range(1, len(other) + 1):
        clock.t += 5
        calls.clear()
        out, n = rs.maybe_rescue(_body(other[:k]), 10.0)
        assert n == 0 and len(calls) == 1
    (track,) = [t for t in rs._convs.values() if t.first == rs._first_key(other)]
    view = _req_view(other)
    assert (len(other), view.chain[len(other)], view.prefix) in track.entries


def test_a_reader_merged_late_never_makes_the_others_look_stale():
    """A folded span's readers merge in at their own past times: the others,
    read within the hour, are pruned or collapsed against the newest read,
    never against an older one merged later."""
    from ctx.rescue import _ANY_PREFIX, _MAX_SPAN_READERS, _note_reader, _read_by_other

    now = 10_000.0

    def recent():
        readers: dict[str, float] = {}
        for i in range(_MAX_SPAN_READERS):
            _note_reader(readers, f"P{i}", now - 100 + i)
        return readers

    readers = recent()
    _note_reader(readers, "Q", now - 5_400)  # read an hour and a half ago: none it kept lives
    assert "Q" not in readers and len(readers) == _MAX_SPAN_READERS and _read_by_other(readers, "P0", now)
    readers = recent()
    _note_reader(readers, "Q", now - 3_000)  # one more that may live: any prefix may
    assert readers == {_ANY_PREFIX: now - 100 + _MAX_SPAN_READERS - 1}
    assert _read_by_other(readers, "P0", now)
    _note_reader(readers, "P0", now - 50)
    _note_reader(readers, "P0", now - 4_000)  # merged later at its own past time
    assert readers == {_ANY_PREFIX: now - 100 + _MAX_SPAN_READERS - 1, "P0": now - 50}


def test_a_retry_whose_original_request_was_forgotten_is_guessed_at_its_own_end(tmp_path):
    """In doubt, a transcript's previous request is guessed among three
    (a retry's own, a side question's, the turn before), else one a message
    shorter. Once its key forgot a request it saw, a retry may be one of
    those: the guess is the request's own end, so forgetting only makes an
    epoch dearer."""
    from ctx.rescue import _MAX_SEEN_REQUESTS, RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    first = {"role": "user", "content": "shared task"}
    t = [first, *_turns("t", 6)]
    rs.maybe_rescue(_body(t), 10.0)
    (track,) = rs._convs.values()
    view = _req_view(t)
    n = len(t)
    assert rs._previous_end(track, view) == n  # its own request was seen
    for i in range(_MAX_SEEN_REQUESTS - 1):
        s = [first, {"role": "assistant", "content": f"sib {i}"}, {"role": "user", "content": f"go {i}"}]
        clock.t += 1
        rs.maybe_rescue(_body(s), 10.0)
    assert (n, view.chain[n]) in track.seen and not track.seen_lost
    more = t + [{"role": "user", "content": "more"}]
    assert rs._previous_end(track, _req_view(more)) == n  # a side question's: the request it extends
    clock.t += 1
    rs.maybe_rescue(_body([first, {"role": "assistant", "content": "sib x"}, {"role": "user", "content": "go x"}]), 10.0)
    assert (n, view.chain[n]) not in track.seen
    assert rs._previous_end(track, view) == n  # a retry of the forgotten request
    assert track.seen_lost
    assert rs._previous_end(track, _req_view(more)) == n + 1  # its own, not one a message shorter


def _deep_read_session() -> list[list[dict]]:
    steps = [[{"role": "user", "content": "refactor app.py"}], _read_turn("r1", "src/app.py")]
    steps += [_bash_turn(f"b{i}") for i in range(25)]
    return steps


def test_a_deep_dead_read_is_kept_while_the_cache_is_warm(tmp_path):
    """The Read is 52 messages back: eliding it rewrites the conversation,
    which 900 fewer tokens a request does not pay back."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs, _ = _replay(rs, _deep_read_session(), clock=clock)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 30
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert rs.last_epoch is None and n == 0
    assert json.loads(out) == json.loads(_body(msgs))


@pytest.mark.parametrize("ttl,gap,fires", [
    ("5m", 300 + 61, True),
    ("5m", 300 + 59, False),
    ("1h", 300 + 61, False),
    ("1h", 3600 + 61, True),
])
def test_a_cold_cache_elides_every_dead_block_for_free(tmp_path, ttl, gap, fires):
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs, _ = _replay(rs, _deep_read_session(), ttl=ttl, clock=clock)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 10
    out, n = rs.maybe_rescue(_body(msgs, ttl=ttl), 10.0)
    assert n == 0  # warm
    clock.t += gap  # the user stepped away
    msgs = msgs + _bash_turn("after")
    out, n = rs.maybe_rescue(_body(msgs, ttl=ttl), 10.0)
    if fires:
        assert rs.last_epoch == "cold" and _stubbed(out) == {"r1"}
    else:
        assert rs.last_epoch is None and n == 0


def test_a_client_that_caches_nothing_gets_every_dead_block_elided_at_once(tmp_path):
    """No cache_control anywhere: the API caches nothing, so every token is
    billed at the input price on every request and an elision rebuilds no
    cache. Even a deep dead Read goes as soon as it is dead."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs, out = _replay(rs, _deep_read_session(), ttl=None, clock=clock)
    assert _stubbed(out) == set()  # nothing is dead yet
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 10
    out, n = rs.maybe_rescue(_body(msgs, ttl=None), 10.0)
    assert rs.last_epoch == "cold" and _stubbed(out) == {"r1"} and n == 1
    # live blocks still wait for the threshold
    assert rs._elide_ids.keys() == {"r1"}


def test_a_conversation_never_seen_before_is_not_called_cold(tmp_path):
    """Cold is per key: that another conversation's entries died says nothing
    of this one, which the proxy first sees part way through. Its earlier
    requests may have written entries as long-lived as any."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    other = [{"role": "user", "content": "another conversation"}] + _bash_turn("z0")
    rs.maybe_rescue(_body(other), 10.0)
    clock.t += 400
    msgs = [m for s in _deep_read_session() for m in s] + _edit_turn("e1", "src/app.py")
    _, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 0 and rs.last_epoch is None
    clock.t += 3000  # its own unseen entries may live an hour from when it was first seen
    _, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 0 and rs.last_epoch is None


@pytest.mark.parametrize(("evicted", "uptime"), [(False, 3700.0), (True, 3700.0), (False, 3650.0)])
def test_a_proxy_up_longer_than_any_entry_lives_knows_an_unseen_keys_cache(
        tmp_path, monkeypatch, evicted, uptime):
    """Every request that could have left an entry that still lives came
    through the proxy, and none under this key: its first request seen is
    cold. Not if the proxy dropped the key's track: then it saw requests
    under the key and no longer knows when. Nor if the proxy has run for
    less than an hour and a minute: an entry written just before it started
    may still live."""
    from ctx import rescue
    from ctx.rescue import RescueState

    monkeypatch.setattr(rescue, "_MAX_TRACKED_CONVERSATIONS", 2)
    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    start = clock.t
    msgs = [m for s in _deep_read_session() for m in s] + _edit_turn("e1", "src/app.py")
    if evicted:
        rs.maybe_rescue(_body(msgs[:1]), 10.0)
        for i in range(2):
            clock.t += 5
            rs.maybe_rescue(_body([{"role": "user", "content": f"other {i}"}]), 10.0)
    clock.t = start + uptime
    _, n = rs.maybe_rescue(_body(msgs), 10.0)
    if evicted or uptime < 3660:
        assert n == 0 and rs.last_epoch is None
    else:
        assert rs.last_epoch == "cold" and "r1" in rs._elide_ids


def _old_large_session() -> list[dict]:
    msgs = [{"role": "user", "content": "investigate"}] + _bash_turn("big", 6000)
    for i in range(25):
        msgs += _bash_turn(f"b{i}")
    return msgs


def test_old_large_results_wait_for_the_threshold_and_open_at_the_ceiling(tmp_path):
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 70.0, break_even=True, clock=_Clock())
    assert rs.ceiling_pct == 85.0
    body = _body(_old_large_session())
    for pct in (None, 10.0, 75.0, 84.9):  # below the threshold, or deep and warm
        out, n = rs.maybe_rescue(body, pct)
        assert n == 0 and rs.last_epoch is None, pct
    out, n = rs.maybe_rescue(body, 85.0)
    assert rs.last_epoch == "ceiling" and "big" in _stubbed(out)
    out2, _ = rs.maybe_rescue(body, 10.0)  # frozen: stays elided below the threshold
    assert out2 == out and rs.last_epoch is None


@pytest.mark.parametrize("pct,ceiling", [(0.0, 15.0), (70.0, 85.0), (80.0, 90.0), (95.0, 95.0)])
def test_the_ceiling_is_fifteen_points_over_the_threshold_capped_at_90(tmp_path, pct, ceiling):
    from ctx.rescue import RescueState

    assert RescueState(tmp_path, pct, break_even=True).ceiling_pct == ceiling


def test_without_a_threshold_break_even_never_elides_live_blocks(tmp_path):
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 0.0, break_even=True, clock=_Clock())
    for pct in (50.0, 99.0):
        out, n = rs.maybe_rescue(_body(_old_large_session()), pct)
        assert n == 0 and rs.last_epoch is None


def test_an_unpriced_model_is_charged_the_highest_write_read_ratio(tmp_path):
    """For each lifetime written: at an hour a write costs twice the base
    input price, so the table's highest ratio is higher there (Fable's 80 to
    its 50), and an unpriced model writing for an hour is charged that."""
    import json as _json

    from ctx.rescue import UNPRICED_WRITE_READ_RATIO, UNPRICED_WRITE_READ_RATIO_1H, RescueState

    rs = RescueState(tmp_path, 70.0, break_even=True)
    assert rs._write_read_ratio("claude-sonnet-5-5", 300.0, 10_000) == pytest.approx(25.0)
    assert rs._write_read_ratio("claude-sonnet-5-5", 3600.0, 10_000) == pytest.approx(40.0)
    assert rs._write_read_ratio("claude-fable-5-2", 3600.0, 10_000) == pytest.approx(80.0)
    assert rs._write_read_ratio("mystery-model", 300.0, 10_000) == UNPRICED_WRITE_READ_RATIO
    assert rs._write_read_ratio("", None, 0) == UNPRICED_WRITE_READ_RATIO
    assert rs._write_read_ratio("mystery-model", 3600.0, 10_000) == UNPRICED_WRITE_READ_RATIO_1H
    # an override row with no usable cache read price is charged the same
    (tmp_path / ".ctx-prices.json").write_text(_json.dumps({"models": [{
        "match": "free-reads", "in": 3.0, "out": 15.0, "cache_write": 3.75, "cache_read": 0.0}]}))
    rs = RescueState(tmp_path, 70.0, break_even=True, workspace_root=tmp_path)
    assert rs._write_read_ratio("free-reads", 300.0, 10_000) == UNPRICED_WRITE_READ_RATIO
    assert rs._write_read_ratio("free-reads", 3600.0, 10_000) == UNPRICED_WRITE_READ_RATIO_1H


def test_a_failed_price_lookup_is_charged_the_highest_ratio_for_its_lifetime(tmp_path, monkeypatch):
    from ctx import pricing
    from ctx.rescue import UNPRICED_WRITE_READ_RATIO, UNPRICED_WRITE_READ_RATIO_1H, RescueState

    def broken(*a, **k):
        raise RuntimeError("no table")

    monkeypatch.setattr(pricing, "price_match", broken)
    rs = RescueState(tmp_path, 70.0, break_even=True)
    assert rs._write_read_ratio("claude-sonnet-5-5", 300.0, 10_000) == UNPRICED_WRITE_READ_RATIO
    assert rs._write_read_ratio("claude-opus-5-5", 3600.0, 10_000) == UNPRICED_WRITE_READ_RATIO_1H


def test_the_unpriced_ratios_are_the_shipped_tables_highest():
    """So a table update that adds a dearer write is caught here."""
    from ctx import pricing
    from ctx.rescue import UNPRICED_WRITE_READ_RATIO, UNPRICED_WRITE_READ_RATIO_1H

    five, hour = [], []
    for row in pricing.load_table(None)["models"]:
        price = pricing._usable_price(row)
        if price is None:
            continue
        cards = [(price.input, price.cache_write, price.cache_read)]
        if price.long_context is not None:
            lc = price.long_context
            cards.append((lc.input, lc.cache_write, lc.cache_read))
        for base_in, write, read in cards:
            if read > 0:
                five.append(write / read)
                hour.append(2.0 * base_in / read)
    assert max(five) == pytest.approx(UNPRICED_WRITE_READ_RATIO)
    assert max(hour) == pytest.approx(UNPRICED_WRITE_READ_RATIO_1H)


def test_break_even_epochs_keep_every_sent_prefix_until_their_cut(tmp_path):
    """The Prompt-Cache Law under break-even: a request with no new epoch
    extends the previous one byte for byte, an epoch changes nothing before
    the first block it freezes, and a stub once sent never changes."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    steps = [[{"role": "user", "content": "work"}]]
    for k in range(12):
        steps.append(_read_turn(f"r{k}", f"src/m{k % 4}.py", 2500))
        steps.append(_bash_turn(f"b{k}", 200))
        if k % 3 == 2:
            steps.append(_edit_turn(f"e{k}", f"src/m{k % 4}.py"))
    msgs: list[dict] = []
    prev = None
    epochs = 0
    for step in steps:
        msgs = msgs + step
        clock.t += 5
        frozen_tr, frozen_tu = set(rs._elide_ids), set(rs._elide_tool_use_ids)
        out = json.loads(rs.maybe_rescue(_body(msgs), 10.0)[0])["messages"]
        new_tr, new_tu = set(rs._elide_ids) - frozen_tr, set(rs._elide_tool_use_ids) - frozen_tu
        for m in out:  # the breakpoint moves with the last block; compare without it
            if isinstance(m["content"], str):
                m["content"] = [{"type": "text", "text": m["content"]}]
            for b in m["content"]:
                b.pop("cache_control", None)
        if prev is not None:
            head = out[: len(prev)]
            if rs.last_epoch is None:
                assert head == prev
            else:
                epochs += 1
                # the first message holding a block this epoch froze ...
                cut = min(
                    i for i, m in enumerate(msgs) if isinstance(m["content"], list)
                    for b in m["content"]
                    if (b.get("type") == "tool_result" and b.get("tool_use_id") in new_tr)
                    or (b.get("type") == "tool_use" and b.get("id") in new_tu)
                )
                # ... is where the sent prompt first changes; nothing before it does
                first = next(i for i, (a, b) in enumerate(zip(head, prev)) if a != b)
                assert first == cut and head[:cut] == prev[:cut]
                for a, b in zip(head, prev):  # only newly frozen blocks differ
                    for x, y in zip(a["content"], b["content"]) if isinstance(a["content"], list) else []:
                        if x != y:
                            key = x.get("tool_use_id") or x.get("id")
                            assert "ctx rescue" not in json.dumps(y) and key in (
                                rs._elide_ids.keys() | rs._elide_tool_use_ids.keys()
                            )
        prev = out
    assert epochs >= 2


def test_last_epoch_is_per_thread_and_resets_each_call(tmp_path):
    import threading

    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 70.0, break_even=True, clock=_Clock())
    steps = [[{"role": "user", "content": "t"}]] + [_bash_turn(f"b{i}") for i in range(4)]
    msgs, _ = _replay(rs, steps + [_read_turn("r1", "a.py"), _edit_turn("e1", "a.py")])
    assert rs.last_epoch == "break_even"
    seen = []
    th = threading.Thread(target=lambda: seen.append(rs.last_epoch))
    th.start(); th.join()
    assert seen == [None]
    rs.maybe_rescue(_body(msgs), 10.0)
    assert rs.last_epoch is None


def test_the_threshold_trigger_reports_its_epochs_too(tmp_path):
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 70.0)
    rs.maybe_rescue(json.dumps({"messages": _old_large_session()}).encode(), 80.0)
    assert rs.last_epoch == "threshold"


# ------------------------------------------------------------------ the wire
def test_wire_names_what_opened_an_epoch_only_when_one_did(tmp_path):
    from ctx.proxy import _Observer

    def record(sub, req_obs):
        d = tmp_path / sub
        d.mkdir()
        _Observer(d, "ws").record(path="/v1/messages", status=200, req_obs=req_obs,
                                  usage={}, beta_1m_header=False)
        return json.loads((d / "wire.jsonl").read_text())

    base = {"req_bytes": 10, "messages": 1, "model": "m"}
    assert "rescue_epoch" not in record("a", dict(base))
    assert "rescue_epoch" not in record("b", dict(base, rescue_epoch=None))
    assert record("c", dict(base, rescue_epoch="cold"))["rescue_epoch"] == "cold"


@pytest.mark.parametrize(
    "stream, usage, fallbacks, lo",
    [
        (False, {"cache_creation_input_tokens": 40,
                 "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 40}}, False, 3600.0),
        (True, {"cache_creation_input_tokens": 40,
                "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 40}}, False, 3600.0),
        (False, {"cache_creation_input_tokens": 0}, False, 300.0),
        # A server tool's own five-minute write, after a read at the breakpoint.
        (False, {"cache_creation_input_tokens": 2000,
                 "cache_creation": {"ephemeral_5m_input_tokens": 2000, "ephemeral_1h_input_tokens": 0}}, False, 300.0),
        (True, {"cache_creation_input_tokens": 2000,
                "cache_creation": {"ephemeral_5m_input_tokens": 2000, "ephemeral_1h_input_tokens": 0}}, False, 300.0),
        # No breakdown: which lifetime was written is unknown.
        (False, {"cache_creation_input_tokens": 40}, False, 300.0),
        # With server-side fallbacks the usage may be another model's.
        (False, {"cache_creation_input_tokens": 40,
                 "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 40}}, True, 300.0),
    ],
    ids=["json-1h", "sse-1h", "read", "json-server-tool", "sse-server-tool", "no-breakdown", "fallbacks"],
)
def test_proxy_tells_rescue_whether_a_request_wrote_its_last_entry(tmp_path, stream, usage, fallbacks, lo):
    """The proxy hands each response's usage to rescue: a request first seen
    part way through a transcript, whose last entry may be one from before
    the proxy started, counts it as written for its hour once the response
    reports an hour-long cache write, in a JSON body or a stream, and as
    possibly read (five minutes) otherwise: no write, a server tool's own
    five-minute write, a write without its breakdown by lifetime, or a
    request that allows server-side fallbacks."""
    import http.client
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from ctx.proxy import _make_server

    class _Upstream(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            u = {"input_tokens": 3, "output_tokens": 5, "cache_read_input_tokens": 900, **usage}
            if stream:
                events = [
                    ("message_start", {"type": "message_start", "message": {"model": MODEL, "usage": u}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0,
                                             "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {
                        "type": "text_delta", "text": '{"ephemeral_1h_input_tokens": 7}'}}),
                    ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 9}}),
                    ("message_stop", {"type": "message_stop"}),
                ]
                resp = b"".join(f"event: {n}\ndata: {json.dumps(d)}\n\n".encode() for n, d in events)
                ctype = "text/event-stream"
            else:
                resp = json.dumps({"model": MODEL, "usage": u}).encode()
                ctype = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    srv = _make_server(0, f"http://127.0.0.1:{up.server_address[1]}", tmp_path / "state", "ws",
                       rescue_break_even=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        doc = json.loads(_body(_bash_transcript()[:5], ttl="1h"))
        if stream:
            doc["stream"] = True
        if fallbacks:
            doc["fallbacks"] = "default"
        payload = json.dumps(doc).encode()
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        conn.request("POST", "/v1/messages", body=payload,
                     headers={"Content-Type": "application/json", "Content-Length": str(len(payload))})
        conn.getresponse().read()
        conn.close()
        wire = tmp_path / "state" / "wire.jsonl"  # written after the usage reaches rescue
        deadline = time.monotonic() + 5
        while not (wire.is_file() and wire.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.02)
        (track,) = srv.ctx_rescue._convs.values()
        (entry,) = track.entries.values()
        assert (entry.lo, entry.hi) == (lo, 3600.0)
        # The observer's record keeps its four counters.
        rec = json.loads(wire.read_text().splitlines()[-1])
        assert "cache_creation" not in rec["usage"] and "ephemeral_1h_input_tokens" not in rec["usage"]
    finally:
        srv.shutdown(); srv.server_close(); up.shutdown(); up.server_close()


def test_proxy_in_break_even_mode_elides_dead_reads_and_says_why(tmp_path):
    import http.client
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from ctx.proxy import _make_server

    class _Upstream(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.server.captured.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            resp = json.dumps({"model": MODEL, "usage": {"input_tokens": 9000, "output_tokens": 5}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    up.captured = []
    threading.Thread(target=up.serve_forever, daemon=True).start()
    state = tmp_path / "state"
    srv = _make_server(0, f"http://127.0.0.1:{up.server_address[1]}", state, "ws", rescue_break_even=True)
    assert srv.ctx_rescue is not None and srv.ctx_rescue.break_even
    assert srv.ctx_rescue.threshold_pct == 0.0
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def post(payload: bytes) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        conn.request("POST", "/v1/messages", body=payload,
                     headers={"Content-Type": "application/json", "Content-Length": str(len(payload))})
        conn.getresponse().read()
        conn.close()

    try:
        msgs: list[dict] = []
        steps = [[{"role": "user", "content": "fix"}]] + [_bash_turn(f"b{i}") for i in range(4)]
        for step in steps + [_read_turn("r1", "src/app.py"), _edit_turn("e1", "src/app.py")]:
            msgs = msgs + step
            post(_body(msgs))
        assert all(not _stubbed(c) for c in up.captured[:-1])
        assert _stubbed(up.captured[-1]) == {"r1"}

        def epochs() -> list[str]:
            wf = state / "wire.jsonl"
            if not wf.is_file():
                return []
            out = []
            for line in wf.read_text().splitlines():
                try:
                    out.append(json.loads(line).get("rescue_epoch"))
                except json.JSONDecodeError:
                    continue
            return out

        deadline = time.monotonic() + 5
        while len(epochs()) < 7 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert epochs() == [None] * 6 + ["break_even"]
    finally:
        srv.shutdown(); srv.server_close(); up.shutdown(); up.server_close()


# ---------------------------------------------------------------- CLI wiring
def test_proxy_parser_accepts_rescue_break_even():
    from ctx.cli import _build_parser as build_parser

    ns = build_parser().parse_args(
        ["proxy", "--port", "1", "--upstream", "u", "--state-dir", "s", "--rescue-break-even"]
    )
    assert ns.rescue_break_even is True and ns.rescue_pct == 0.0
    assert ns.workspace_root is None
    ns = build_parser().parse_args(["proxy", "--port", "1", "--upstream", "u", "--state-dir", "s",
                                    "--workspace-root", "/w"])
    assert ns.rescue_break_even is False and ns.workspace_root == "/w"


def test_cmd_proxy_passes_break_even_to_the_server(monkeypatch):
    from argparse import Namespace

    import ctx.proxy as proxy_mod
    from ctx.commands.hosts import cmd_proxy

    seen = {}
    monkeypatch.setattr(proxy_mod, "serve_proxy", lambda *a, **kw: seen.update(kw) or 0)
    ns = Namespace(port=1, upstream="u", state_dir="s", workspace_id="", rescue_pct=70.0,
                   rescue_break_even=True, workspace_root="/w")
    cmd_proxy(ns)
    assert seen.get("rescue_break_even") is True and seen.get("rescue_pct") == 70.0
    assert seen.get("workspace_root") == Path("/w")
    seen.clear()
    cmd_proxy(Namespace(port=1, upstream="u", state_dir="s", workspace_id="", rescue_pct=0.0))
    assert seen.get("workspace_root") is None and seen.get("rescue_break_even") is False


def test_the_proxy_queues_a_burst_of_connections_it_has_not_yet_accepted(tmp_path):
    """Every relayed request opens its own connection, so parallel subagents
    or `claude -p` runs arrive as a burst. socketserver's default backlog of 5
    reset or stalled the rest; connections the proxy has not accepted yet are
    now queued (64 here, to a server not yet serving)."""
    import socket

    from ctx.proxy import _make_server

    server = _make_server(0, "http://127.0.0.1:9", tmp_path)
    conns = []
    try:
        assert server.request_queue_size >= 128
        for _ in range(64):
            conns.append(socket.create_connection(server.server_address[:2], timeout=2))
    finally:
        for c in conns:
            c.close()
        server.server_close()
    assert len(conns) == 64


def test_start_proxy_passes_break_even_to_the_child(tmp_path, monkeypatch):
    import ctx.wrap as wrap_mod

    argvs = []

    class _P:
        def __init__(self, argv, **kw):
            argvs.append(argv)

    monkeypatch.setattr(wrap_mod.subprocess, "Popen", _P)
    monkeypatch.setattr(wrap_mod, "_wait_for_port", lambda *a: True)
    wrap_mod._start_proxy(tmp_path, "ctx", 70.0, True)
    wrap_mod._start_proxy(tmp_path, "ctx", 0.0, True)
    wrap_mod._start_proxy(tmp_path, "ctx", 70.0, False)
    be = ["--rescue-break-even", "--workspace-root", str(tmp_path)]
    assert argvs[0][-5:] == ["--rescue-pct", "70.0", *be]
    assert "--rescue-pct" not in argvs[1] and argvs[1][-3:] == be
    assert "--rescue-break-even" not in argvs[2] and "--workspace-root" not in argvs[2]


def test_an_explicit_workspace_root_reaches_the_price_table(tmp_path, monkeypatch):
    """With CTX_PRIVATE_LEDGERS_* the proxy dir is not the `ctx wrap` layout,
    so the root cannot be inferred; the explicit one is used."""
    from ctx.proxy import _make_server

    odd = tmp_path / "state" / "ledgers" / "k" / "proxy"
    srv = _make_server(0, "http://127.0.0.1:1", odd, "ws", rescue_break_even=True,
                       workspace_root=tmp_path / "repo")
    try:
        assert srv.ctx_rescue.workspace_root == tmp_path / "repo"
    finally:
        srv.server_close()
    srv = _make_server(0, "http://127.0.0.1:1", tmp_path / "s2", "ws", rescue_break_even=True)
    try:
        assert srv.ctx_rescue.workspace_root is None
    finally:
        srv.server_close()


def test_a_conversation_keeps_its_key_when_the_client_moves_its_breakpoints():
    from ctx.rescue import RescueState

    key = RescueState._conversation_key
    plain = [{"role": "user", "content": "task"}]
    marked = [{"role": "user", "content": [{"type": "text", "text": "task", "cache_control": {"type": "ephemeral"}}]}]
    assert key({"model": MODEL}, plain) == key({"model": MODEL}, marked)
    assert key({"model": MODEL}, plain) != key({"model": "claude-haiku-5-5"}, plain)
    assert key({"model": MODEL}, plain) != key({"model": MODEL}, [{"role": "user", "content": "other"}])


# ----------------------------------------------- what the review turned up
def _shallow_read_steps() -> list[list[dict]]:
    steps = [[{"role": "user", "content": "fix app.py"}]] + [_bash_turn(f"b{i}") for i in range(4)]
    return steps + [_read_turn("r1", "src/app.py"), _edit_turn("e1", "src/app.py")]


@pytest.mark.parametrize("gap,fires", [(5.0, True), (150.0, True), (250.0, False)])
def test_a_cut_only_counts_on_cache_entries_that_are_surely_alive(tmp_path, gap, fires):
    """An entry lives five minutes from the last request that read it. With a
    request every 250 s, the entry before the Read was last read 250 s ago:
    it may be gone (more than 300 - 60 s), so a cut there is priced as a full
    rewrite, and the epoch waits."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    _replay(rs, _shallow_read_steps(), clock=clock, gap=gap)
    assert (rs.last_epoch == "break_even") is fires


def test_entries_from_before_an_idle_gap_are_not_reused_after_it(tmp_path):
    """A cold request with nothing to elide rewrites the cache; the next
    request must not price a cut as if the entries from before the gap were
    still there."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    steps = _shallow_read_steps()
    msgs, _ = _replay(rs, steps[:-1], clock=clock)  # up to the Read
    clock.t += 900  # idle: the next request is cold, and nothing is dead yet
    msgs = msgs + _bash_turn("after")
    _, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert n == 0 and rs.last_epoch is None
    clock.t += 5
    msgs = msgs + _edit_turn("e1", "src/app.py")
    _, n = rs.maybe_rescue(_body(msgs), 10.0)
    # Only the cold request's own end is cached, and it lies past the Read: the
    # cut would rewrite everything, which 900 tokens a request does not repay.
    assert n == 0 and rs.last_epoch is None


def test_break_even_cut_prices_an_uncertain_entry_against_the_epoch():
    from ctx.rescue import break_even_cut

    tokens = [100] * 30
    tokens[27] = 1000
    cumpos = list(range(31))
    # Entry 26 may have expired: without the epoch the request reads 28 either
    # way, so the doubt only matters for the cut, which then writes everything.
    sure = break_even_cut(tokens, cumpos, [28, 26], {27: 900}, ratio=25.0, horizon=10)
    doubt = break_even_cut(tokens, cumpos, [28, 26], {27: 900}, ratio=25.0, horizon=10, reusable=[28])
    assert sure is not None and doubt is None


def _view(msgs: list[dict], *ends: int, ttl: float = 300.0, prefix: str = "p"):
    """A request for ``msgs`` with breakpoints ending at ``ends``."""
    from ctx.rescue import _CacheView, _prefix_chain

    return _CacheView(prefix, {e: (ttl, ttl) for e in ends}, _prefix_chain(msgs))


def test_a_live_entry_evicted_vouches_for_no_transcript_until_the_key_is_quiet():
    """The tracker keeps a bounded number of entries per key. Once it drops
    one that may still live, it cannot tell whose it was, so it vouches for
    no transcript under the key (each one's previous request is taken to be
    cached again) until no entry under the key may live."""
    from ctx.rescue import COLD_MARGIN_S, _ConvTrack

    msgs = [{"role": "user", "content": "t"}] + _bash_turn("a") + _bash_turn("b")
    track = _ConvTrack()
    track.record(_view(msgs[:3], 3), 0.0)
    assert track.vouched(10.0) and not track.dropped
    for i in range(16):
        other = [{"role": "user", "content": f"other {i}"}] + _bash_turn(f"o{i}")
        track.record(_view(other, 1, 3), 1.0 + i)
    assert not track.mine(_view(msgs, 5)) and track.dropped
    assert not track.vouched(20.0)
    quiet = 16.0 + 300.0 + COLD_MARGIN_S
    assert not track.vouched(quiet - 1.0)
    assert track.vouched(quiet + 1.0)


def test_an_end_whose_message_changed_is_not_counted_as_cached():
    from ctx.rescue import _ConvTrack

    msgs = [{"role": "user", "content": "t"}] + _bash_turn("a") + _bash_turn("b")
    track = _ConvTrack()
    track.record(_view(msgs[:3], 3), 0.0)
    track.record(_view(msgs, 5), 10.0, maybe={3: (300.0, 300.0)}, surely=3)
    assert track.live(_view(msgs), 20.0) == [3, 5]
    # a changed message 2 changes every entry past it, not only the one ending there
    rewound = msgs[:2] + [_tr("a", "different output")] + msgs[3:]
    assert track.live(_view(rewound), 20.0) == []
    assert track.live(_view(msgs[:2] + [_tr("a", "different output")]), 20.0) == []
    assert track.live(_view(msgs), 400.0) == []  # both entries expired
    assert sorted(track.mine(_view(msgs))) == [3, 5]
    assert track.mine(_view(msgs, prefix="another system prompt")) == {}


def test_the_messages_own_ttl_decides_when_the_conversation_goes_cold():
    from ctx.rescue import _cache_view

    msgs = json.loads(_body([{"role": "user", "content": "t"}], ttl="5m"))["messages"]
    doc = {"system": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral", "ttl": "1h"}}]}
    assert _cache_view(doc, msgs).ends == {1: (300.0, 300.0)}
    # a breakpoint on system alone caches no message: billed in full, as uncached
    assert _cache_view(doc, [{"role": "user", "content": "t"}]).ttls is None
    assert _cache_view({}, []).ttls is None
    # automatic caching's top-level breakpoint caches through the last message
    auto = _cache_view({"cache_control": {"type": "ephemeral"}}, [{"role": "user", "content": "t"}] * 3)
    assert auto.ends == {3: (300.0, 300.0)}


def test_images_count_by_what_they_are_billed_at_not_their_base64():
    from ctx.rescue import _block_tokens

    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 1_000_000}}
    block = {"type": "tool_result", "tool_use_id": "x", "content": [image]}
    assert 1_500 <= _block_tokens(block) <= 1_800
    pdf = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "A" * 750_000}}
    assert 15_000 <= _block_tokens({"type": "tool_result", "tool_use_id": "y", "content": [pdf]}) <= 20_000


@pytest.mark.parametrize("source", ["base64", "url", "file"])
def test_an_image_counts_as_a_full_size_one_whatever_its_source(source):
    """An image is billed by its pixels, whether it comes as base64, by URL or
    by file id: a URL's few characters are not what it costs. Both counts (a
    block's, and the prompt estimate's) agree."""
    from ctx.rescue import _block_tokens, _estimate_prompt_tokens

    src = {
        "base64": {"type": "base64", "media_type": "image/png", "data": "A" * 400_000},
        "url": {"type": "url", "url": "https://example.com/screenshot.png"},
        "file": {"type": "file", "file_id": "file_011CNha8iCJcU1wXNR6q4V8w"},
    }[source]
    image = {"type": "image", "source": src}
    assert 1_500 <= _block_tokens(image) <= 1_800
    assert 1_500 <= _block_tokens({"type": "tool_result", "tool_use_id": "x", "content": [image]}) <= 1_800
    doc = {"model": MODEL, "messages": [{"role": "user", "content": [image]}]}
    assert 1_500 <= _estimate_prompt_tokens(doc, doc["messages"]) <= 1_900


@pytest.mark.parametrize("pages", ["text", "document", "images"])
def test_a_pdf_read_a_page_range_at_a_time_is_not_dead_content(tmp_path, pages):
    """Claude Code must read a PDF past ten pages a range at a time, and sends
    the pages as text, a PDF document or one image per page. Pages 21-40 do
    not supersede pages 1-20: neither the next request nor a cold one after a
    pause stubs them."""
    import base64

    from ctx.rescue import RescueState

    def content(first: int) -> object:
        if pages == "text":
            return f"--- page {first} ---\n" * 4000
        data = base64.b64encode(bytes(range(256)) * (1200 if pages == "document" else 150)).decode()
        if pages == "document":
            return [{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}}]
        return [{"type": "text", "text": "PDF pages extracted: 20 page(s) from /w/spec.pdf"}] + [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}}
            for _ in range(20)
        ]

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    m: list[dict] = [{"role": "user", "content": "summarise sections 1-4 of spec.pdf"}]
    rs.maybe_rescue(_body(m), None)
    for tid, first, rng in (("p1", 1, "1-20"), ("p2", 21, "21-40")):
        clock.t += 8
        m += [_tu(tid, "Read", {"file_path": "/w/spec.pdf", "pages": rng}), {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "content": content(first)}]}]
        out, _ = rs.maybe_rescue(_body(m), None)
        assert rs.last_epoch is None and not _stubbed(out)
    clock.t += 400
    m += [{"role": "assistant", "content": "A summary."}, {"role": "user", "content": "compare section 2 with 7"}]
    out, _ = rs.maybe_rescue(_body(m), None)
    assert not _stubbed(out)
    rs.close()


def test_documents_count_by_their_text_or_at_least_a_page():
    """A plain-text document is billed by its text: it counts as the same text
    in a text block does, not by the base64 rule. A PDF sent by URL or file id,
    whose length the proxy cannot see, counts at least as a page (an image's
    1,600 tokens); a base64 one by its length. Both counts agree."""
    from ctx.rescue import _block_tokens, _estimate_prompt_tokens

    text = "lorem ipsum dolor sit amet " * 4000
    textdoc = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": text}}
    textblk = {"type": "text", "text": text}
    assert abs(_block_tokens(textdoc) - _block_tokens(textblk)) < 50

    def estimate(block):
        doc = {"model": MODEL, "messages": [{"role": "user", "content": [block]}]}
        return _estimate_prompt_tokens(doc, doc["messages"])

    assert abs(estimate(textdoc) - estimate(textblk)) < 50
    for src in ({"type": "url", "url": "https://example.com/a.pdf"}, {"type": "file", "file_id": "file_011CN"}):
        pdf = {"type": "document", "source": src, "title": "a.pdf"}
        assert 1_600 <= _block_tokens(pdf) <= 1_700
        assert 1_600 <= estimate(pdf) <= 1_800
    b64 = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "A" * 750_000}}
    assert 18_000 <= _block_tokens(b64) <= 19_500 and 18_000 <= estimate(b64) <= 19_500
    b64["context"] = "c" * 40_000  # billed as text beside the document
    assert 28_000 <= _block_tokens(b64) <= 29_500 and 28_000 <= estimate(b64) <= 29_500


def test_an_edit_is_credited_with_its_payload_not_its_whole_call():
    from ctx.rescue import _layout

    small = _tu("s", "Edit", {"file_path": "a.py", "old_string": "x", "new_string": "y"})
    big = _tu("b", "Write", {"file_path": "a.py", "content": "w" * 4000})
    lay = _layout([small, big], set(), set())
    assert lay.tu_at["s"][1] <= 0 < lay.tu_at["b"][1] <= 1000


@pytest.mark.parametrize("bad", [
    {"epochs": 1, "elide_ids": {"t0": 1}, "result_notes_by_id": {"t0": None}},
    {"epochs": 1, "elide_ids": {"t0": True}},
    {"epochs": "1", "elide_ids": {"t0": 1}},
    {"epochs": 1, "elide_ids": {"t0": 0}},
    {"epochs": 1, "elide_ids": []},
])
def test_a_state_file_with_wrong_types_is_quarantined_not_coerced(tmp_path, bad):
    from ctx.rescue import RescueState

    (tmp_path / "rescue.json").write_text(json.dumps(bad))
    rs = RescueState(tmp_path, 70.0)
    assert rs.degraded_reason == "rescue_state_reset"
    assert rs._elide_ids == {} and rs._result_notes == {}
    assert (tmp_path / "rescue.json.corrupt").exists()


def test_an_older_state_file_is_converted_once_so_its_notice_is_not_repeated(tmp_path, capsys):
    from ctx.rescue import RescueState

    (tmp_path / "rescue.json").write_text(json.dumps({"epochs": 4, "elide": [0, 1]}))
    rs = RescueState(tmp_path, 70.0)
    assert rs.degraded_reason == "rescue_state_legacy_ordinals_ignored"
    rs.close()
    saved = json.loads((tmp_path / "rescue.json").read_text())
    assert saved == {"epochs": 4, "elide_ids": {}, "elide_tool_use_ids": {}}
    capsys.readouterr()
    again = RescueState(tmp_path, 70.0)
    assert again.degraded_reason is None and again._epochs == 4
    assert "legacy" not in capsys.readouterr().err


def test_pruning_frozen_ids_is_named(tmp_path, monkeypatch, capsys):
    from ctx import rescue
    from ctx.rescue import RescueState

    monkeypatch.setattr(rescue, "MAX_FROZEN_IDS", 2)
    rs = RescueState(tmp_path, 70.0)
    rs._freeze({"a": None, "b": None}, {})
    assert rs.degraded_reason is None
    rs._freeze({"c": None}, {})
    assert rs.degraded_reason == "rescue_frozen_ids_pruned"
    assert "rescue_frozen_ids_pruned" in capsys.readouterr().err


def test_a_proxy_with_no_usage_yet_estimates_fullness_from_the_body(tmp_path):
    """A resumed session after a proxy restart: no response has reported usage,
    and the transcript may be past the window, so the request's own size
    stands in for the window percentage."""
    from ctx.rescue import RescueState

    msgs = [{"role": "user", "content": "resume"}]
    for i in range(20):
        msgs += _bash_turn(f"t{i}", 40_000)  # about 200K tokens
    body = json.dumps({"model": MODEL, "messages": msgs}).encode()
    plain = RescueState(tmp_path / "a", 70.0)
    assert plain.maybe_rescue(body, None)[1] == 0
    est = RescueState(tmp_path / "b", 70.0, estimate_budget=lambda model: 200_000)
    out, n = est.maybe_rescue(body, None)
    assert n == 14 and est.last_epoch == "threshold"
    small = json.dumps({"model": MODEL, "messages": msgs[:5]}).encode()
    assert RescueState(tmp_path / "c", 70.0, estimate_budget=lambda m: 200_000).maybe_rescue(small, None)[1] == 0
    # A measured percentage always wins over the estimate.
    assert RescueState(tmp_path / "d", 70.0, estimate_budget=lambda m: 200_000).maybe_rescue(body, 10.0)[1] == 0


@pytest.mark.parametrize("break_even", [False, True])
def test_the_estimate_prices_a_screenshot_as_billed_not_by_its_base64(tmp_path, break_even):
    """One 900 KB base64 screenshot is about 1,600 billed tokens: counted as
    bytes / 4 it would read as 116% full and open an epoch at 5% real fullness."""
    from ctx.rescue import RescueState

    shot = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 900_000}}
    msgs = [{"role": "user", "content": [{"type": "text", "text": "what is wrong here?"}, shot]}]
    for i in range(10):
        msgs += _bash_turn(f"t{i}", 3000)
    msgs[-1]["content"][0]["cache_control"] = {"type": "ephemeral"}
    body = json.dumps({"model": MODEL, "messages": msgs}).encode()
    kw = {"break_even": True, "clock": _Clock()} if break_even else {}
    rs = RescueState(tmp_path, 70.0, estimate_budget=lambda m: 200_000, **kw)
    out, n = rs.maybe_rescue(body, None)
    assert n == 0 and rs.last_epoch is None and out == body


def test_the_proxy_gives_rescue_a_working_budget_estimate(tmp_path):
    from ctx.proxy import _make_server

    srv = _make_server(0, "http://127.0.0.1:1", tmp_path, "ws", rescue_pct=70.0)
    try:
        assert srv.ctx_rescue._estimate_budget("claude-sonnet-5-5") == 200_000
    finally:
        srv.server_close()


# ------------------------------------------- fullness is per conversation
def _subagent_session() -> list[dict]:
    msgs = [{"role": "user", "content": "subtask: look around"}] + _bash_turn("sbig", 6000)
    for i in range(25):
        msgs += _bash_turn(f"s{i}")
    return msgs


@pytest.mark.parametrize("break_even", [False, True])
def test_one_conversations_fullness_never_opens_anothers_epoch(tmp_path, break_even):
    """The proxy passes no fullness; each conversation uses its own last
    response's (note_budget_pct), so a subagent's first request is not
    rescued because the main session is nearly full, and the main session's
    next request still is."""
    from ctx.rescue import RescueState

    kw = {"break_even": True, "clock": _Clock()} if break_even else {}
    rs = RescueState(tmp_path, 70.0, estimate_budget=lambda model: 200_000, **kw)
    main = _body(_old_large_session())
    _, n = rs.maybe_rescue(main, None)  # small body: the estimate is far below 70%
    assert n == 0 and rs.last_epoch is None
    rs.note_budget_pct(95.0)  # the main session's response: 95% full

    sub = _body(_subagent_session())
    out, n = rs.maybe_rescue(sub, None)
    assert n == 0 and rs.last_epoch is None and not _stubbed(out)
    rs.note_budget_pct(4.0)  # the subagent's response lands last

    out, n = rs.maybe_rescue(main, None)  # the main session still reads its own 95%
    assert rs.last_epoch == ("ceiling" if break_even else "threshold")
    assert "big" in _stubbed(out) and n > 0
    out, _ = rs.maybe_rescue(sub, None)  # and the subagent keeps its own 4%
    assert not _stubbed(out) and rs.last_epoch is None


def test_note_budget_pct_ignores_junk_and_requests_it_did_not_see(tmp_path):
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 70.0)
    rs.note_budget_pct(90.0)  # no request on this thread yet: nothing to attach it to
    assert all(t.pct is None for t in rs._convs.values())
    rs.maybe_rescue(_body(_old_large_session()), None)
    for junk in (None, True, float("nan"), -1.0, "90"):
        rs.note_budget_pct(junk)
    assert [t.pct for t in rs._convs.values()] == [None]
    rs.maybe_rescue(b"not json", None)  # a request it could not read clears the thread's key
    rs.note_budget_pct(90.0)
    assert [t.pct for t in rs._convs.values()] == [None]


def test_the_proxy_feeds_each_conversation_its_own_fullness(tmp_path):
    """End to end: the upstream reports a nearly full prompt for the main
    session and a small one for a subagent; the subagent's requests in
    between never carry stubs, and the main session's next request does."""
    import http.client
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from ctx.proxy import _make_server

    class _Upstream(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.server.captured.append(raw)
            first = json.loads(raw)["messages"][0]["content"]
            tokens = 190_000 if "investigate" in json.dumps(first) else 8_000
            resp = json.dumps({"model": MODEL, "usage": {"input_tokens": tokens, "output_tokens": 5}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    up.captured = []
    threading.Thread(target=up.serve_forever, daemon=True).start()
    srv = _make_server(0, f"http://127.0.0.1:{up.server_address[1]}", tmp_path / "state", "ws",
                       rescue_pct=70.0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    wire = tmp_path / "state" / "wire.jsonl"

    def post(payload: bytes) -> bytes:
        before = len(up.captured)
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        conn.request("POST", "/v1/messages", body=payload,
                     headers={"Content-Type": "application/json", "Content-Length": str(len(payload))})
        conn.getresponse().read()
        conn.close()
        # The proxy notes the fullness before the response ends (see the
        # next test); waiting for the wire record as well keeps this one
        # about whose fullness each request reads.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if wire.is_file() and len(wire.read_text().splitlines()) > before:
                break
            time.sleep(0.01)
        return up.captured[-1]

    try:
        main, sub = _body(_old_large_session()), _body(_subagent_session())
        assert not _stubbed(post(main))  # nothing known yet; the estimate is small
        assert not _stubbed(post(sub))   # the main session is at 95%, the subagent is not
        assert "big" in _stubbed(post(main))  # its own 95% opens the epoch
        assert not _stubbed(post(sub))
    finally:
        srv.shutdown(); srv.server_close(); up.shutdown(); up.server_close()



@pytest.mark.parametrize("framing", ["sse", "json", "sse_http10", "json_window"])
def test_the_next_request_sent_as_the_response_ends_sees_its_fullness(tmp_path, monkeypatch, framing):
    """The proxy notes a response's fullness before the client has the end
    of it (a stream's last chunk, the last bytes of a body framed by its
    Content-Length, or, to an HTTP/1.0 client, before the connection that
    ends it closes), not after the observation that follows: the main
    session's next request, sent the moment the response ended, opens the
    epoch its 95% calls for, however long the proxy then takes. Fullness is
    of the request's own model's window: with the working budget at the
    whole window, 190K tokens fill a fifth of Sonnet's, and nothing opens."""
    import http.client
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import ctx.proxy as P

    class _Upstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.server.captured.append(raw)
            usage = {"input_tokens": 190_000, "output_tokens": 5}
            if framing.startswith("json"):
                # Long enough to come in several reads, its usage last.
                text = [{"type": "text", "text": "x" * 50_000}]
                resp = json.dumps({"model": MODEL, "content": text, "usage": usage}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return
            events = [
                {"type": "message_start", "message": {"model": MODEL, "usage": usage}},
                {"type": "message_delta", "usage": {"output_tokens": 5}},
                {"type": "message_stop"},
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for ev in events:
                data = f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode()
                self.wfile.write(b"%x\r\n%b\r\n" % (len(data), data))
            self.wfile.write(b"0\r\n\r\n")

    real_observe = P._observe_request

    def slow_observe(*args, **kwargs):
        time.sleep(1.0)  # what the proxy does after the response
        return real_observe(*args, **kwargs)

    real_release = P._RelayHandler._release

    def slow_release(self, *args, **kwargs):
        time.sleep(1.0)  # pooling the upstream connection, after the relay
        return real_release(self, *args, **kwargs)

    monkeypatch.setattr(P, "_observe_request", slow_observe)
    monkeypatch.setattr(P._RelayHandler, "_release", slow_release)
    if framing == "json_window":
        monkeypatch.setenv("CTX_WORKING_BUDGET_TOKENS", "window")
    up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    up.captured = []
    threading.Thread(target=up.serve_forever, daemon=True).start()
    srv = P._make_server(0, f"http://127.0.0.1:{up.server_address[1]}", tmp_path / "state", "ws",
                         rescue_pct=70.0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def post(payload: bytes) -> bytes:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        if framing == "sse_http10":
            conn._http_vsn, conn._http_vsn_str = 10, "HTTP/1.0"
        conn.request("POST", "/v1/messages", body=payload,
                     headers={"Content-Type": "application/json", "Content-Length": str(len(payload))})
        conn.getresponse().read()
        conn.close()
        return up.captured[-1]

    try:
        main = _body(_old_large_session())
        assert not _stubbed(post(main))  # nothing known yet; the estimate is small
        stubbed = _stubbed(post(main))  # sent the moment the first ended
        assert ("big" in stubbed) is (framing != "json_window")
    finally:
        srv.shutdown(); srv.server_close(); up.shutdown(); up.server_close()

# ------------------------------------------- a rewound branch gets its block back
def _superseded_read_session(tmp_path, clock):
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    steps = [[{"role": "user", "content": "fix app.py"}]]
    steps += [_bash_turn(f"b{i}") for i in range(4)]
    steps += [_read_turn("r1", "src/app.py"), _edit_turn("e1", "src/app.py")]
    msgs, out = _replay(rs, steps, clock=clock)
    assert _stubbed(out) == {"r1"} and rs._result_evidence == {"r1": "e1"}
    return rs, msgs


def _rewound(msgs: list[dict]) -> list[dict]:
    """Claude Code's rewind: back to just after the Read, then a new prompt."""
    return msgs[:-2] + [{"role": "assistant", "content": "ok"},
                        {"role": "user", "content": "actually, leave app.py alone"}]


def test_a_read_frozen_as_superseded_is_live_again_once_the_edit_is_rewound(tmp_path):
    from ctx.rescue import RescueState

    clock = _Clock()
    rs, msgs = _superseded_read_session(tmp_path, clock)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(_rewound(msgs)), 10.0)
    assert n == 0 and "r1" not in _stubbed(out)
    assert "superseded" not in out.decode()
    assert rs.last_stats.get("evidence_gone") == 1
    # the original branch, still holding the edit, keeps its stub byte-for-byte
    full, _ = rs.maybe_rescue(_body(msgs + _bash_turn("b9")), 10.0)
    assert _stubbed(full) == {"r1"}
    # and so does a restarted proxy, which reads the evidence from rescue.json
    rs.close()
    saved = json.loads((tmp_path / "rescue.json").read_text())
    assert saved["result_evidence_by_id"] == {"r1": "e1"}
    again = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    out, _ = again.maybe_rescue(_body(_rewound(msgs)), 10.0)
    assert "r1" not in _stubbed(out)
    full2, _ = again.maybe_rescue(_body(msgs + _bash_turn("b9")), 10.0)
    assert full2 == full


def test_a_resolved_failed_edit_is_live_again_once_its_fix_is_rewound(tmp_path):
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 70.0, break_even=True, clock=_Clock())
    failed = [
        _tu("f1", "Edit", {"file_path": "src/app.py", "old_string": "nope " * 800, "new_string": "x " * 800}),
        _tr("f1", "<tool_use_error>String to replace not found in file.</tool_use_error>", is_error=True),
    ]
    steps = [[{"role": "user", "content": "fix app.py"}]] + [_bash_turn(f"b{i}") for i in range(4)]
    steps += [_read_turn("r0", "src/app.py", size=400), failed, _edit_turn("e2", "src/app.py")]
    msgs, out = _replay(rs, steps)
    assert {"f1"} <= _stubbed(out)
    assert rs._result_evidence.get("f1") == "e2" and rs._tool_use_evidence.get("f1") == "e2"
    rewound = msgs[:-2] + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "stop"}]
    out, _ = rs.maybe_rescue(_body(rewound), 10.0)
    assert "f1" not in _stubbed(out)


def test_the_evidence_is_the_first_later_call_that_kills_the_block():
    """A rewind drops a suffix: the first later edit is the last one to go,
    so the block stays dead exactly as long as that one is present."""
    from ctx.rescue import plan_epoch_details

    msgs = [{"role": "user", "content": "go"}]
    msgs += _read_turn("r1", "a.py") + _edit_turn("e1", "a.py") + _edit_turn("e2", "a.py")
    msgs += _read_turn("r2", "b.py") + _read_turn("r3", "b.py")
    plan = plan_epoch_details(msgs, keep_recent=10**9)
    ev = {plan.tool_result_ids[o]: e for o, e in plan.result_evidence.items()}
    assert ev == {"r1": "e1", "r2": "r3"}
    # an old large result has no evidence: nothing can make it live again
    plan = plan_epoch_details([{"role": "user", "content": "go"}] + _bash_turn("big", 6000)
                              + [m for i in range(8) for m in _bash_turn(f"b{i}")], keep_recent=2)
    assert plan.elide_tool_results and plan.result_evidence == {}


def test_a_state_file_without_evidence_still_elides_its_blocks(tmp_path):
    """rescue.json written before evidence existed: its blocks stay elided."""
    from ctx.rescue import RescueState

    (tmp_path / "rescue.json").write_text(json.dumps({
        "epochs": 1, "elide_ids": {"r1": 1}, "result_notes_by_id": {"r1": "superseded_edit:app.py"},
    }))
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=_Clock())
    msgs = [{"role": "user", "content": "fix app.py"}] + _read_turn("r1", "src/app.py")
    out, n = rs.maybe_rescue(_body(msgs + [{"role": "assistant", "content": "ok"},
                                           {"role": "user", "content": "go on"}]), 10.0)
    assert n == 1 and _stubbed(out) == {"r1"}


@pytest.mark.parametrize("bad", [{"r1": 5}, {"r1": None}, ["r1"]])
def test_malformed_evidence_quarantines_the_state_file(tmp_path, bad):
    from ctx.rescue import RescueState

    with pytest.raises(ValueError):
        RescueState._parse_text(json.dumps({"epochs": 1, "elide_ids": {"r1": 1},
                                            "result_evidence_by_id": bad}))


# ------------------------------------------- what the mutation review turned up
def test_an_epoch_freezes_only_the_blocks_its_priced_cut_covers(tmp_path):
    """A deep dead Read and a shallow one: the shallow one pays, the deep one
    would rewrite the cached conversation, so only the shallow one goes."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    steps = [[{"role": "user", "content": "work"}], _read_turn("rd", "src/a.py")]
    steps += [_bash_turn(f"b{i}") for i in range(22)]
    steps += [_read_turn("rs", "src/b.py"), _edit_turn("ea", "src/a.py"), _edit_turn("eb", "src/b.py")]
    _, out = _replay(rs, steps, clock=clock)
    assert rs._elide_ids.keys() == {"rs"} and _stubbed(out) == {"rs"}


def test_a_superseded_write_payload_goes_as_soon_as_it_is_dead(tmp_path):
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    write = [_tu("w1", "Write", {"file_path": "src/app.py", "content": "x = 1\n" * 800}),
             _tr("w1", "File created successfully at: src/app.py")]
    steps = [[{"role": "user", "content": "write app.py"}]] + [_bash_turn(f"b{i}") for i in range(3)]
    steps += [write]
    _, out = _replay(rs, steps, clock=clock)
    assert _stubbed(out) == set()  # the latest write of the file is live
    steps += [_edit_turn("e1", "src/app.py")]
    msgs = [m for st in steps for m in st]
    clock.t += 5
    out, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert rs.last_epoch == "break_even" and "w1" in rs._elide_tool_use_ids
    assert _stubbed(out) == {"w1"} and "x = 1\nx = 1" not in out.decode()


def test_a_deep_superseded_write_payload_goes_when_the_cache_is_cold(tmp_path):
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    write = [_tu("w1", "Write", {"file_path": "src/app.py", "content": "x = 1\n" * 300}),
             _tr("w1", "File created successfully at: src/app.py")]
    steps = [[{"role": "user", "content": "write app.py"}], write]
    steps += [_bash_turn(f"b{i}") for i in range(25)] + [_edit_turn("e1", "src/app.py")]
    _, out = _replay(rs, steps, clock=clock)
    assert "w1" not in _stubbed(out)  # deep and warm: kept
    clock.t += 600
    msgs = [m for st in steps for m in st] + _bash_turn("later")
    out, _ = rs.maybe_rescue(_body(msgs), 10.0)
    assert rs.last_epoch == "cold" and "w1" in _stubbed(out)


def _shallow_old_large_session() -> list[list[dict]]:
    steps = [[{"role": "user", "content": "investigate"}], _bash_turn("big", 20_000)]
    return steps + [_bash_turn(f"b{i}") for i in range(7)]


def test_an_old_large_result_goes_between_the_threshold_and_the_ceiling_when_it_pays(tmp_path):
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    _, out = _replay(rs, _shallow_old_large_session(), pct=60.0, clock=clock)
    assert "big" not in _stubbed(out)  # below the threshold: a live block stays
    msgs = [m for st in _shallow_old_large_session() for m in st] + _bash_turn("next")
    clock.t += 5
    out, _ = rs.maybe_rescue(_body(msgs), 75.0)
    assert rs.last_epoch == "break_even" and "big" in _stubbed(out)


def test_without_a_threshold_a_shallow_old_large_result_is_never_elided(tmp_path):
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    _, out = _replay(rs, _shallow_old_large_session(), pct=99.0, clock=clock)
    assert _stubbed(out) == set() and not rs._elide_ids


def test_only_reachability_decides_a_cut_over_a_large_prefix_and_a_tiny_tail():
    """The entry at the cut is cached but 25 positions back: out of the
    lookback, the cut rewrites the 50K-token prefix; in reach, it pays."""
    from ctx.rescue import break_even_cut

    tokens = [10_000] * 5 + [10] * 26
    cumpos = list(range(len(tokens) + 1))
    args = dict(ratio=12.5, horizon=10)
    assert break_even_cut(tokens, cumpos, [30, 5], {5: 900}, **args) is None
    got = break_even_cut(tokens, cumpos, [30, 5], {5: 900}, lookback=1000, **args)
    assert got is not None and got[1] == 5


def test_a_run_of_parallel_tool_calls_is_one_lookback_position():
    from ctx.rescue import _layout

    msgs = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "two at once"},
            {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "ls"}},
            {"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": "pwd"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "a", "content": "x"},
            {"type": "tool_result", "tool_use_id": "b", "content": "y"},
            {"type": "text", "text": "and then"},
        ]},
    ]
    assert _layout(msgs, (), ()).cumpos == [0, 1, 3, 5]


def test_a_frozen_block_is_laid_out_at_its_stub_size(tmp_path):
    from ctx.rescue import _STUB_TOKENS, _layout

    msgs = [{"role": "user", "content": "go"}] + _read_turn("r1", "a.py", 8000)
    live = _layout(msgs, (), ())
    frozen = _layout(msgs, {"r1"}, ())
    assert live.tokens[2] > 1500 and frozen.tokens[2] == _STUB_TOKENS
    assert "r1" in live.tr_at and "r1" not in frozen.tr_at


def test_a_tool_use_id_that_appears_twice_is_never_frozen(tmp_path):
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 70.0)
    big = {"file_path": "src/app.py", "content": "y = 2\n" * 400}
    msgs = [{"role": "user", "content": "go"}]
    msgs += [_tu("w1", "Write", big), _tr("w1", "ok")] + [_tu("w1", "Write", big), _tr("w2", "ok")]
    for i in range(8):
        msgs += _bash_turn(f"b{i}")
    rs.maybe_rescue(_body(msgs), 80.0)
    assert "w1" not in rs._elide_tool_use_ids


def test_entries_past_an_epochs_cut_match_only_what_still_sends_the_blocks_as_they_were():
    """An epoch changed message 25 on: the entries past it match no request
    that sends the change, and still match one that does not (a branch
    rewound before the call that made the block dead)."""
    from ctx.rescue import _ConvTrack

    msgs = [{"role": "user", "content": f"m{i}"} for i in range(40)]
    stubbed = msgs[:25] + [{"role": "user", "content": "stub"}] + msgs[26:]
    track = _ConvTrack()
    for n in (10, 20, 30):
        track.record(_view(msgs[:n], n), float(n))
    track.record(_view(stubbed[:32], 32), 100.0, maybe={20: (300.0, 300.0)}, surely=20)
    assert {e: x.maybe for e, x in track.mine(_view(stubbed[:32])).items()} == {10: 10.0, 20: 100.0, 32: 100.0}
    assert track.live(_view(stubbed[:32]), 100.0) == [10, 20, 32]
    assert track.live(_view(msgs[:32]), 100.0) == [10, 20, 30]


def test_the_payback_horizon_is_the_turns_so_far_capped_at_fifty(tmp_path, monkeypatch):
    from ctx import rescue
    from ctx.rescue import RescueState

    seen = []
    real = rescue.break_even_cut
    monkeypatch.setattr(rescue, "break_even_cut", lambda *a, **kw: seen.append(kw["horizon"]) or real(*a, **kw))
    for turns, want in ((8, 8), (70, 50)):
        rs = RescueState(tmp_path / str(turns), 70.0, break_even=True, clock=_Clock())
        steps = [[{"role": "user", "content": "go"}]] + [_bash_turn(f"b{i}") for i in range(turns - 2)]
        steps += [_read_turn("r1", "src/app.py"), _edit_turn("e1", "src/app.py")]
        seen.clear()
        rs.maybe_rescue(_body([m for st in steps for m in st]), 10.0)
        assert seen == [want]


def test_each_breakpoint_keeps_its_own_lifetime():
    """Mixed lifetimes, as Anthropic's docs recommend them (a long-lived
    document first, a rolling five-minute breakpoint last): each breakpoint
    writes its own entry, with its own lifetime."""
    from ctx.rescue import _breakpoint_ttls, _CacheView

    msgs = [
        {"role": "user", "content": [{"type": "text", "text": "a", "cache_control": {"type": "ephemeral", "ttl": "1h"}}]},
        {"role": "user", "content": [{"type": "text", "text": "b", "cache_control": {"type": "ephemeral"}}]},
    ]
    assert _breakpoint_ttls({}, msgs) == {1: (3600.0, 3600.0), 2: (300.0, 300.0)}
    assert _breakpoint_ttls({}, list(reversed(msgs))) == {1: (300.0, 300.0), 2: (3600.0, 3600.0)}
    assert _CacheView("p", _breakpoint_ttls({}, msgs)).ttls == (300.0, 3600.0)


# ------------------------------------------- second review: rewinds, estimates, cache markers
def _sys_only_body(messages: list[dict]) -> bytes:
    """A client whose only breakpoint is on its system prompt."""
    return json.dumps({
        "model": MODEL,
        "system": [{"type": "text", "text": "you are helpful", "cache_control": {"type": "ephemeral"}}],
        "messages": messages,
    }).encode()


def test_a_redo_after_a_rewind_freezes_the_block_again_under_a_later_entry(tmp_path):
    """Rewind past the edit that killed a Read, then redo the edit: the Read is
    dead again and goes again. The first entry is kept, so the branch that
    still holds the first edit keeps its stub byte for byte."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs, msgs = _superseded_read_session(tmp_path, clock)
    original = msgs + _bash_turn("b9")
    clock.t += 5
    before, _ = rs.maybe_rescue(_body(original), 10.0)
    redo = _rewound(msgs) + _edit_turn("e1b", "src/app.py")
    clock.t += 5
    out, _ = rs.maybe_rescue(_body(redo), 10.0)
    assert _stubbed(out) == {"r1"} and rs.last_epoch is not None
    note = rs._result_notes["r1"]
    assert rs._result_evidence == {"r1": "e1"}
    assert rs._result_alts == {"r1": [(note, "e1b")]}
    clock.t += 5
    after, _ = rs.maybe_rescue(_body(original), 10.0)
    assert after == before
    # a branch holding neither edit gets the Read verbatim
    clock.t += 5
    neither, _ = rs.maybe_rescue(_body(_rewound(msgs)), 10.0)
    assert "r1" not in _stubbed(neither)
    rs.close()
    saved = json.loads((tmp_path / "rescue.json").read_text())
    assert saved["result_alternates_by_id"] == {"r1": [[note, "e1b"]]}
    again = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    assert again._result_alts == {"r1": [(note, "e1b")]}
    assert again.maybe_rescue(_body(redo), 10.0)[0] == out
    assert again.maybe_rescue(_body(original), 10.0)[0] == before


def _old_read_rewound(tmp_path):
    """Threshold mode: a large Read, superseded and old, frozen with its
    edit as evidence; then a rewind to just after the Read and more work."""
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 70.0)
    msgs = [{"role": "user", "content": "fix app.py"}]
    msgs += _read_turn("r1", "src/app.py", size=20000) + _edit_turn("e1", "src/app.py")
    for i in range(8):
        msgs += _bash_turn(f"b{i}")
    out, _ = rs.maybe_rescue(_body(msgs, ttl=None), 80.0)
    assert "r1" in _stubbed(out) and rs._result_evidence["r1"] == "e1"
    rew = msgs[:3] + [{"role": "assistant", "content": "ok"},
                      {"role": "user", "content": "leave app.py alone; do other things"}]
    for i in range(10):
        rew += _bash_turn(f"c{i}")
    return rs, rew


def test_the_threshold_trigger_reclaims_a_block_a_rewind_brought_back(tmp_path):
    rs, rew = _old_read_rewound(tmp_path)
    out, _ = rs.maybe_rescue(_body(rew, ttl=None), 95.0)
    assert rs.last_epoch == "threshold" and "r1" in _stubbed(out)
    r1 = next(b for m in json.loads(out)["messages"] if isinstance(m["content"], list)
              for b in m["content"] if b.get("tool_use_id") == "r1")
    assert "superseded" not in r1["content"]  # old and large: no edit to name
    assert rs._result_alts == {"r1": [(None, None)]}


def test_a_frozen_id_gains_only_a_bounded_number_of_later_entries(tmp_path, monkeypatch):
    import ctx.rescue as rescue_mod

    monkeypatch.setattr(rescue_mod, "MAX_FROZEN_ALTERNATES", 0)
    rs, rew = _old_read_rewound(tmp_path)
    out, _ = rs.maybe_rescue(_body(rew, ttl=None), 95.0)
    assert "r1" not in _stubbed(out) and rs._result_alts == {}


def test_apply_elision_gives_an_ids_note_only_to_a_block_it_selected_by_id(tmp_path):
    """Selected by ordinal on a branch without the id's evidence: elided, but
    never under a note naming an edit the branch does not hold."""
    from ctx.rescue import apply_elision

    msgs = [{"role": "user", "content": "go"}] + _read_turn("r1", "app.py")
    out, n = apply_elision(
        msgs, {0}, tmp_path, elide_ids={"r1"},
        result_notes_by_id={"r1": "superseded_edit:app.py"}, result_evidence_by_id={"r1": "e1"},
    )
    assert n == 1 and "superseded" not in json.dumps(out)


@pytest.mark.parametrize("bad", [
    {"r1": "x"}, {"r1": [["n"]]}, {"r1": [[1, None]]}, ["r1"],
])
def test_malformed_later_entries_quarantine_the_state_file(bad):
    from ctx.rescue import RescueState

    with pytest.raises(ValueError):
        RescueState._parse_text(json.dumps({"epochs": 1, "elide_ids": {"r1": 1},
                                            "result_alternates_by_id": bad}))


@pytest.mark.parametrize("break_even", [False, True])
@pytest.mark.parametrize("how", ["restart", "model_switch"])
def test_the_estimate_counts_frozen_blocks_at_their_stub_size(tmp_path, break_even, how):
    """A resumed session after a proxy restart, or the same transcript under
    another model: the request goes out with every frozen block stubbed, so
    the estimate must not count them at full size and open an epoch the
    conversation's real fullness is far below."""
    from ctx.rescue import RescueState, _estimate_prompt_tokens

    budget = 200_000

    def body(msgs, model=MODEL):
        return json.loads(_body(msgs, model=model)) | {}

    clock = _Clock()
    kw = {"break_even": True, "clock": clock} if break_even else {}
    msgs = [{"role": "user", "content": "task"}]
    for i in range(30):
        msgs += _bash_turn(f"a{i}", 16_000)
    rs = RescueState(tmp_path, 60.0, estimate_budget=lambda m: budget, **kw)
    clock.t += _SETTLED
    out, n = rs.maybe_rescue(_body(msgs), 62.0)
    assert n > 20
    sent = 100 * len(out) / 4 / budget
    assert sent < 40
    if how == "restart":
        rs.close()
        rs = RescueState(tmp_path, 60.0, estimate_budget=lambda m: budget, **kw)
        model = MODEL
    else:
        model = "claude-opus-5-5"
    frozen = set(rs._elide_ids)
    doc = body(msgs, model)
    est = 100 * _estimate_prompt_tokens(doc, doc["messages"], rs._elide_ids, ()) / budget
    assert est < 45  # about what is sent, not the 120% of the raw transcript
    rs.maybe_rescue(_body(msgs, model=model), None)
    assert rs.last_epoch is None and set(rs._elide_ids) == frozen


def test_the_estimate_leaves_out_tools_the_api_defers(tmp_path):
    from ctx.rescue import _estimate_prompt_tokens

    msgs = [{"role": "user", "content": "hi"}]
    tool = {"name": "search_everything", "description": "d" * 80_000, "input_schema": {"type": "object"}}
    eager = {"model": MODEL, "tools": [tool], "messages": msgs}
    deferred = {"model": MODEL, "tools": [tool | {"defer_loading": True}], "messages": msgs}
    assert _estimate_prompt_tokens(eager, msgs) > 20_000
    assert _estimate_prompt_tokens(deferred, msgs) < 100


def test_a_rewound_branch_is_not_handed_the_fullness_measured_before_it(tmp_path):
    """The conversation key survives a rewind (same model, same first message),
    but the fullness the pre-rewind branch's last response reported does not
    describe the shorter branch: it is estimated afresh."""
    from ctx.rescue import RescueState

    msgs = [{"role": "user", "content": "task"}]
    for i in range(40):
        msgs += _bash_turn(f"a{i}", 6000)
    rs = RescueState(tmp_path, 70.0, estimate_budget=lambda m: 200_000)
    rs.maybe_rescue(_body(msgs), 50.0)
    rs.note_budget_pct(95.0)
    branch = msgs[:21] + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "instead, do this"}]
    out, n = rs.maybe_rescue(_body(branch), None)
    assert n == 0 and rs.last_epoch is None
    # the branch that grew from the measured request still uses it
    rs.maybe_rescue(_body(msgs), 50.0)
    rs.note_budget_pct(95.0)
    _, n = rs.maybe_rescue(_body(msgs + _bash_turn("next", 6000)), None)
    assert n > 0 and rs.last_epoch == "threshold"


def test_a_breakpoint_on_the_system_prompt_alone_caches_no_message(tmp_path):
    """Only the system prompt is cached, so every message token is billed at
    the input price on every request: eliding rebuilds nothing, and a deep
    dead Read goes as soon as it is dead, as for a client that caches nothing."""
    from ctx.rescue import RescueState, _cache_view

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    msgs: list[dict] = []
    for step in _deep_read_session():
        msgs = msgs + step
        clock.t += 5
        rs.maybe_rescue(_sys_only_body(msgs), None)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 5
    doc = json.loads(_sys_only_body(msgs))
    assert _cache_view(doc, msgs).ttls is None
    out, _ = rs.maybe_rescue(_sys_only_body(msgs), None)
    assert rs.last_epoch == "cold" and _stubbed(out) == {"r1"}


def test_a_breakpoint_inside_a_tool_results_content_counts_as_message_caching():
    from ctx.rescue import _breakpoint_ttls

    nested = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [
        {"type": "text", "text": "out", "cache_control": {"type": "ephemeral", "ttl": "1h"}}]}]}
    assert _breakpoint_ttls({}, [{"role": "user", "content": "go"}, nested]) == {2: (3600.0, 3600.0)}
    plain = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "out"}]}
    assert _breakpoint_ttls({}, [plain]) == {}


# ------------------------------------------- third review: shared keys, exact savings, marks
def _turns(tag: str, n: int) -> list[dict]:
    return [{"role": "assistant" if i % 2 else "user", "content": f"{tag}{i}"} for i in range(1, n)]


def test_transcripts_that_share_a_key_keep_their_own_cache_entries():
    """Two subagents given the same prompt share a conversation key. One's
    request must not overwrite the other's entry at the same end, and an
    epoch that changes what one sends leaves the other's entries alone."""
    from ctx.rescue import _ConvTrack

    first = {"role": "user", "content": "same task"}
    a = [first] + _turns("a", 12)
    b = [first] + _turns("b", 12)
    track = _ConvTrack()
    track.record(_view(a[:10], 10), 0.0)
    track.record(_view(b[:10], 10), 1.0)  # the same end, another transcript
    assert track.live(_view(a), 2.0) == [10] and track.live(_view(b), 2.0) == [10]
    track.record(_view(b, 12), 3.0)
    assert track.live(_view(a), 4.0) == [10] and track.live(_view(b), 4.0) == [10, 12]
    b = b[:2] + [{"role": "user", "content": "stub"}] + b[3:]  # an epoch in b changed message 2 on
    track.record(_view(b, 12), 5.0)
    assert track.live(_view(a), 6.0) == [10]
    assert track.live(_view(b), 6.0) == [12]


def test_a_siblings_epoch_does_not_make_a_deep_rewrite_look_free(tmp_path):
    """The sibling shares this transcript's first message, and the proxy has
    seen it from there, so its entries are all tracked: its dead Read, just
    past the first message, pays at once. That epoch changes nothing this
    transcript sends, so its warm entries stay tracked: its own deep dead
    Read is still not worth rewriting the conversation for."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs, _ = _replay(rs, _deep_read_session(), clock=clock)
    sibling = [{"role": "user", "content": "refactor app.py"}]
    sibling += _read_turn("q1", "src/app.py") + _edit_turn("f1", "src/app.py")
    for k in (1, 3):
        clock.t += 5
        rs.maybe_rescue(_body(sibling[:k]), 10.0)
    clock.t += 5
    _, n = rs.maybe_rescue(_body(sibling), 10.0)
    assert rs.last_epoch == "break_even" and n == 1 and len(rs._convs) == 1
    track = next(iter(rs._convs.values()))
    assert not track.dropped and track.mine(_req_view(msgs, rs=rs))
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 5
    _, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids


def _multi_edit_session(entries: int) -> list[list[dict]]:
    """A MultiEdit a later edit supersedes, each of whose entries is shorter
    than the diff header and stubs compaction gives it."""
    edits = [{"old_string": f"a{i} = 1\n" * 20, "new_string": f"b{i} = 2\n" * 20} for i in range(entries)]
    steps = [[{"role": "user", "content": "rename things"}]]
    steps += [_bash_turn(f"b{i}") for i in range(6)]
    steps += [[_tu("m1", "MultiEdit", {"file_path": "src/app.py", "edits": edits}),
               _tr("m1", f"Applied {entries} edits to src/app.py")]]
    steps += [_edit_turn("e1", "src/app.py")]
    return steps


@pytest.mark.parametrize("ttl", [None, "5m"])
def test_an_edit_compaction_would_not_shrink_opens_no_epoch(tmp_path, ttl):
    """The candidate's saving is what apply_elision would send, not a fixed
    stub size: a MultiEdit whose entries would each grow is sent as it is, so
    no epoch opens for it, cold (ttl None) or by the cost test."""
    from ctx.rescue import RescueState, _canonical_json_bytes, _elision_saving

    steps = _multi_edit_session(40)
    block = steps[-2][0]["content"][0]
    assert _elision_saving("u", block, None, str(tmp_path), False) is None
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=_Clock())
    msgs, out = _replay(rs, steps, ttl=ttl, clock=rs._clock)
    assert rs.last_epoch is None and "m1" not in rs._elide_tool_use_ids
    assert _canonical_json_bytes(json.loads(out)) == _canonical_json_bytes(json.loads(_body(msgs, ttl=ttl)))


def test_a_dead_result_whose_stub_is_no_smaller_opens_no_epoch(tmp_path):
    """A stub carries its archive's address; under a long state path it is
    longer than a 600-byte Read, which apply_elision then sends as it is."""
    from ctx.rescue import RescueState, _elision_saving

    state = tmp_path / ("d" * 200) / ("e" * 200) / "proxy"
    steps = [[{"role": "user", "content": "fix app.py"}], _read_turn("r1", "src/app.py", 600)]
    steps += [_edit_turn("e1", "src/app.py")]
    block = steps[1][1]["content"][0]
    assert _elision_saving("r", block, "superseded_edit:app.py", str(state), False) is None
    rs = RescueState(state, 70.0, break_even=True, clock=_Clock())
    _replay(rs, steps, ttl=None)
    assert rs.last_epoch is None and "r1" not in rs._elide_ids


def test_the_saving_is_what_apply_elision_removes(tmp_path):
    from ctx.rescue import _block_tokens, _elision_saving, apply_elision

    read = _read_turn("r1", "src/app.py", 4000)
    edit = _multi_edit_session(1)[-2]
    edit[0]["content"][0]["input"]["edits"][0]["new_string"] = "c = 3\n" * 400
    msgs = [{"role": "user", "content": "go"}] + read + edit
    out, n = apply_elision(
        msgs, set(), tmp_path, elide_ids={"r1"}, elide_tool_use_ids={"m1"},
        result_notes_by_id={"r1": "superseded_edit:app.py"},
    )
    assert n == 2
    for kind, i, note in (("r", 2, "superseded_edit:app.py"), ("u", 3, None)):
        before, after = msgs[i]["content"][0], out[i]["content"][0]
        saved = _elision_saving(kind, before, note, str(tmp_path), False)
        assert saved == _block_tokens(before) - _block_tokens(after) > 0


def test_a_prompt_sent_as_a_string_after_a_block_keeps_its_mark():
    """A client wraps its newest prompt in a text block to put a breakpoint on
    it, and sends it as a string on the next request."""
    from ctx.rescue import _message_mark

    plain = {"role": "user", "content": "now tidy up"}
    marked = {"role": "user", "content": [
        {"type": "text", "text": "now tidy up", "cache_control": {"type": "ephemeral"}}]}
    assert _message_mark(plain) == _message_mark(marked)
    assert _message_mark(plain) != _message_mark({"role": "user", "content": "now tidy up!"})


def test_the_fullness_measured_on_a_prompt_carries_to_the_next_tool_round(tmp_path):
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 70.0)
    msgs = [{"role": "user", "content": "task"}]
    for i in range(40):
        msgs += _bash_turn(f"a{i}", 6000)
    msgs += [{"role": "assistant", "content": "done"}, {"role": "user", "content": "now tidy up"}]
    rs.maybe_rescue(_body(msgs), 50.0)
    rs.note_budget_pct(95.0)
    _, n = rs.maybe_rescue(_body(msgs + _bash_turn("next", 6000)), None)
    assert n > 0 and rs.last_epoch == "threshold"


def _nested_body(messages: list[dict]) -> bytes:
    """As _body, but tool_result content is a block list and the breakpoint
    sits on its last block, as some SDKs send it."""
    msgs = json.loads(json.dumps(messages))
    for m in msgs:
        for b in m["content"] if isinstance(m["content"], list) else []:
            if b.get("type") == "tool_result" and isinstance(b.get("content"), str):
                b["content"] = [{"type": "text", "text": b["content"]}]
    last = msgs[-1]
    if isinstance(last["content"], str):
        last["content"] = [{"type": "text", "text": last["content"]}]
    blk = last["content"][-1]
    target = blk["content"][-1] if blk.get("type") == "tool_result" else blk
    target["cache_control"] = {"type": "ephemeral"}
    return json.dumps({"model": MODEL, "messages": msgs}).encode()


def test_a_breakpoint_nested_in_a_result_does_not_hide_the_warm_cache(tmp_path):
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs: list[dict] = []
    for step in _deep_read_session():
        msgs = msgs + step
        clock.t += 5
        rs.maybe_rescue(_nested_body(msgs), 10.0)
    rs.note_budget_pct(42.0)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 30
    track = next(iter(rs._convs.values()))
    sent = json.loads(_nested_body(msgs))["messages"]
    assert track.live(_req_view(msgs, _nested_body(msgs)), clock.t)[-1] == len(msgs) - 2
    assert track.pct_for(sent) == 42.0
    _, n = rs.maybe_rescue(_nested_body(msgs), 10.0)
    assert rs.last_epoch is None and n == 0


# ------------------------------------------- fourth review: unseen transcripts, forks, net savings
def test_a_transcript_whose_entries_siblings_evicted_counts_as_unseen(tmp_path, monkeypatch):
    """Siblings given the same prompt evict this transcript's entries; a new
    sibling then refreshes the entry at the shared prompt. That entry is
    this transcript's too, but out of reach: its previous request must still
    be assumed cached, so its deep dead Read waits."""
    from ctx import rescue
    from ctx.rescue import RescueState

    monkeypatch.setattr(rescue, "_MAX_TRACKED_ENDS", 8)
    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs, _ = _replay(rs, _deep_read_session(), clock=clock, gap=2.0)
    first = msgs[0]
    for k in range(8):
        clock.t += 2
        rs.maybe_rescue(_body([first] + _bash_turn(f"s{k}")), 10.0)
    clock.t += 2
    rs.maybe_rescue(_body([first]), 10.0)
    track = next(iter(rs._convs.values()))
    assert list(track.mine(_req_view(msgs))) == [1]
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 2
    _, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids


def test_an_epoch_forgets_the_entries_of_a_fork_past_its_cut(tmp_path):
    """A fork shares the prefix the epoch froze blocks in, so its entries
    past the cut are stale; reading one under a cut would price a rewrite of
    the whole prompt as cheap."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    shared = [{"role": "user", "content": "investigate"}] + _bash_turn("big", 40000)
    for i in range(40):
        shared += _bash_turn(f"s{i}", 4000)
    a = list(shared)
    rs.maybe_rescue(_body(a), 10.0)
    b = shared + [{"role": "assistant", "content": "forking"}, {"role": "user", "content": "check the tests"}]
    for i in range(3):
        b = b + _bash_turn(f"f{i}", 4000)
        clock.t += 5
        rs.maybe_rescue(_body(b), 10.0)
    a = a + _bash_turn("a1", 4000)
    clock.t += 5
    rs.maybe_rescue(_body(a), 90.0)  # past the ceiling: the plan opens from message 2
    assert rs.last_epoch == "ceiling" and "big" in rs._elide_ids
    b = b + _read_turn("rb", "src/b.py", 20000)
    clock.t += 5
    out, _ = rs.maybe_rescue(_body(b), 10.0)
    assert "big" in _stubbed(out)
    track = next(iter(rs._convs.values()))
    assert list(track.mine(_req_view(b, rs=rs))) == [len(b)]
    b = b + _edit_turn("eb", "src/b.py")
    clock.t += 5
    _, n = rs.maybe_rescue(_body(b), 10.0)
    assert rs.last_epoch is None and n > 0 and "rb" not in rs._elide_ids


def test_the_guessed_entry_of_an_unseen_transcript_is_never_recorded(tmp_path):
    """A resumed session's first request assumes its previous request is
    cached; the next request must not read that guess as a real entry."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs = [{"role": "user", "content": "long resumed task"}]
    for i in range(40):
        msgs += _bash_turn(f"b{i}", 8000)
    msgs += _read_turn("r1", "src/app.py", 20000)
    rs.maybe_rescue(_body(msgs), 10.0)
    track = next(iter(rs._convs.values()))
    assert list(track.mine(_req_view(msgs))) == [len(msgs)]
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 10
    _, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert rs.last_epoch is None and n == 0


def test_a_resolved_failed_edit_that_grows_counts_against_the_epoch(tmp_path):
    """Resolved failed edits are elided whatever their size, so each that
    grows is a loss the epoch must pay for: six of them outweigh the dead
    Read, and the epoch would make every later request bigger."""
    from ctx.rescue import RescueState

    steps = [[{"role": "user", "content": "fix app.py"}]]
    steps += [_bash_turn(f"b{i}", 3000) for i in range(30)]
    steps += [_read_turn("r1", "src/app.py", 2000)]
    for i in range(6):
        old = f"def handler_{i}(request):\n    return compute(request, flag={i})\n"
        steps += [[_tu(f"f{i}", "Edit", {"file_path": "src/app.py", "old_string": old,
                                         "new_string": old.replace("flag", "mode")}),
                   _tr(f"f{i}", "<tool_use_error>String to replace not found in file.</tool_use_error>",
                       is_error=True)]]
    steps += [_edit_turn("e1", "src/app.py")]
    rs = RescueState(tmp_path / ".ctx-session-reads" / "proxy", 70.0, break_even=True, clock=_Clock())
    msgs, out = _replay(rs, steps, clock=rs._clock)
    assert rs.last_epoch is None and not rs._elide_ids and not rs._elide_tool_use_ids
    assert json.loads(out) == json.loads(_body(msgs))


# ------------------------------------------- fifth review: doubtful reads, prefixes, lifetimes, cold
@pytest.mark.parametrize(("gap", "opens"), [(239.0, True), (330.0, False)])
def test_an_entry_read_in_doubt_is_not_counted_as_surely_alive(tmp_path, gap, opens):
    """A Write waits on a permission prompt. Past its lifetime minus a minute
    the entry before it may be gone, so the request after the wait may have
    rewritten everything. An Edit of the same file then makes the Write's
    payload dead: cutting there reads that entry only if it surely lives."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs = [{"role": "user", "content": "build the parser"}]
    rs.maybe_rescue(_body(msgs), 10.0)
    for i in range(12):
        clock.t += 8
        msgs = msgs + _bash_turn(f"b{i}", 16000)
        rs.maybe_rescue(_body(msgs), 10.0)
    msgs = msgs + [_tu("w1", "Write", {"file_path": "src/parser.py", "content": "def parse():\n    pass\n" * 800}),
                   _tr("w1", "File created successfully at: src/parser.py")]
    clock.t += gap  # the user approves the Write
    rs.maybe_rescue(_body(msgs), 10.0)
    assert rs.last_epoch is None
    msgs = msgs + [_tu("e1", "Edit", {"file_path": "src/parser.py", "old_string": "pass", "new_string": "return 1"}),
                   _tr("e1", "Edited src/parser.py")]
    clock.t += 8
    _, n = rs.maybe_rescue(_body(msgs), 10.0)
    assert ("w1" in rs._elide_tool_use_ids) is opens
    assert rs.last_epoch == ("break_even" if opens else None) and (n > 0) is opens


def _with(body: bytes, **fields) -> bytes:
    doc = json.loads(body)
    doc.update(fields)
    return json.dumps(doc).encode()


_TOOLS = [{"name": "Bash", "description": "run", "input_schema": {"type": "object"}}]
_PREFIX_CHANGES = {
    "tools": ({"tools": _TOOLS}, {"tools": _TOOLS + [{"name": "mcp__gh__search", "description": "search",
                                                    "input_schema": {"type": "object"}}]}),
    "system": ({"system": "you are helpful"}, {"system": "you are helpful (output style: explanatory)"}),
    "thinking": ({"thinking": {"type": "enabled", "budget_tokens": 4000}},
                 {"thinking": {"type": "enabled", "budget_tokens": 31999}}),
    "tool_choice": ({"tools": _TOOLS}, {"tools": _TOOLS, "tool_choice": {"type": "any"}}),
}


@pytest.mark.parametrize("change", sorted(_PREFIX_CHANGES))
def test_a_changed_prefix_before_the_messages_leaves_no_cache_entry(tmp_path, change):
    """A changed tool list, system prompt, thinking setting or tool_choice
    invalidates every message cache entry written before it. The request
    after the change wrote the whole conversation, so a cut before its end
    reads nothing."""
    from ctx.rescue import RescueState

    before, after = _PREFIX_CHANGES[change]
    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs = [{"role": "user", "content": "refactor this repo"}]
    rs.maybe_rescue(_with(_body(msgs), **before), 10.0)
    for i in range(8):
        clock.t += 5
        msgs = msgs + _bash_turn(f"b{i}", 20000)
        rs.maybe_rescue(_with(_body(msgs), **before), 10.0)
    msgs = msgs + [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "src/app.py"}},
            {"type": "tool_use", "id": "lb", "name": "Bash", "input": {"command": "ls"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "r1", "content": "# src/app.py\n" + "line = 1\n" * 2222},
            {"type": "tool_result", "tool_use_id": "lb", "content": "ok"}]},
    ]
    clock.t += 5
    rs.maybe_rescue(_with(_body(msgs), **after), 10.0)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 5
    _, n = rs.maybe_rescue(_with(_body(msgs), **after), 10.0)
    assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids


def test_the_prefix_fingerprint_ignores_breakpoints_and_deferred_tools():
    from ctx.rescue import _prefix_fingerprint

    base = {"model": MODEL, "system": [{"type": "text", "text": "s"}], "tools": _TOOLS,
            "messages": [{"role": "user", "content": "a"}]}
    fp = _prefix_fingerprint(base)
    marked = {**base, "system": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}]}
    deferred = {**base, "tools": _TOOLS + [{"name": "late", "defer_loading": True}]}
    longer = {**base, "messages": base["messages"] * 3, "max_tokens": 10, "stream": True}
    assert _prefix_fingerprint(marked) == _prefix_fingerprint(deferred) == _prefix_fingerprint(longer) == fp
    for field, value in (("system", "other"), ("tools", []), ("thinking", {"type": "adaptive"}),
                         ("tool_choice", {"type": "auto"}), ("mcp_servers", [{"name": "gh"}])):
        assert _prefix_fingerprint({**base, field: value}) != fp


def _first_marked_1h(body: bytes) -> bytes:
    """A long-lived document first, marked for an hour, beside the rolling
    five-minute breakpoint on the last block."""
    doc = json.loads(body)
    first = doc["messages"][0]
    if isinstance(first["content"], str):
        first["content"] = [{"type": "text", "text": first["content"]}]
    first["content"][0]["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
    return json.dumps(doc).encode()


def test_five_minute_entries_expire_beside_a_one_hour_breakpoint(tmp_path):
    """After a 400 s pause only the hour-long entry on the first message
    lives. The request after the pause wrote the rest again, so a cut before
    its end reads only the first message."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs = [{"role": "user", "content": "summarize the attached spec\n" + "spec " * 20000}]
    rs.maybe_rescue(_first_marked_1h(_body(msgs)), 10.0)
    for i in range(6):
        clock.t += 5
        msgs = msgs + _bash_turn(f"b{i}", 8000)
        rs.maybe_rescue(_first_marked_1h(_body(msgs)), 10.0)
    msgs = msgs + [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "src/app.py"}},
            {"type": "tool_use", "id": "lb", "name": "Bash", "input": {"command": "npm test"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "r1", "content": "# src/app.py\n" + "line = 1\n" * 2222},
            {"type": "tool_result", "tool_use_id": "lb", "content": "ok " * 50}]},
    ]
    clock.t += 400
    rs.maybe_rescue(_first_marked_1h(_body(msgs)), 10.0)
    assert rs.last_epoch is None
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 5
    _, n = rs.maybe_rescue(_first_marked_1h(_body(msgs)), 10.0)
    assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids


def test_entries_written_for_an_hour_outlive_a_five_minute_request(tmp_path):
    """The client marked an hour until now. Seven minutes on, its first
    request marked five minutes still reads the hour-long entries: the cache
    is warm, and a deep dead Read is not worth rewriting it for."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs: list[dict] = []
    for step in [[{"role": "user", "content": "refactor app.py"}], _read_turn("r1", "src/app.py")]:
        msgs = msgs + step
        rs.maybe_rescue(_body(msgs, ttl="1h"), 10.0)
    for i in range(25):
        clock.t += 5
        msgs = msgs + _bash_turn(f"b{i}", 4000)
        rs.maybe_rescue(_body(msgs, ttl="1h"), 10.0)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 5
    rs.maybe_rescue(_body(msgs, ttl="1h"), 10.0)
    assert rs.last_epoch is None
    clock.t += 420
    msgs = msgs + _bash_turn("after")
    _, n = rs.maybe_rescue(_body(msgs, ttl="5m"), 10.0)
    assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids


def _fixed_typo_session() -> list[dict]:
    """A failed Edit, then the Edit that fixed it: the failed one is resolved,
    and its compaction is larger than the edit."""
    msgs: list[dict] = [{"role": "user", "content": "fix foo"}]
    msgs += [_tu("e1", "Edit", {"file_path": "/w/foo.py", "old_string": "x = 1", "new_string": "x = 2"}),
             _tr("e1", "<tool_use_error>String to replace not found in file.</tool_use_error>", is_error=True)]
    msgs += [_tu("e2", "Edit", {"file_path": "/w/foo.py", "old_string": "x=1", "new_string": "x=2"}),
             _tr("e2", "Edited /w/foo.py")]
    msgs += [{"role": "assistant", "content": [{"type": "text", "text": "done"}]},
             {"role": "user", "content": "thanks"}]
    return msgs


@pytest.mark.parametrize("ttl", ["5m", None])
def test_a_cold_cache_opens_no_epoch_that_saves_nothing(tmp_path, ttl):
    """A cold cache makes a cut free to rebuild, not worth making: an epoch
    whose blocks grow would make every later request bigger."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path / ".ctx-session-reads" / "proxy", 0.0, break_even=True, clock=clock)
    msgs = _fixed_typo_session()
    out, n = rs.maybe_rescue(_body(msgs, ttl=ttl), 10.0)
    assert n == 0 and rs.last_epoch is None
    clock.t += 400
    msgs = msgs + [{"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                   {"role": "user", "content": "more"}]
    out, n = rs.maybe_rescue(_body(msgs, ttl=ttl), 10.0)
    assert n == 0 and rs.last_epoch is None and not rs._elide_tool_use_ids
    assert json.loads(out) == json.loads(_body(msgs, ttl=ttl))


def test_a_cold_epoch_takes_the_cut_that_removes_most(tmp_path):
    """A dead Read early and growing resolved failed edits after it: the cold
    epoch still opens, at the Read, because the cut there removes most."""
    from ctx.rescue import RescueState

    steps = [[{"role": "user", "content": "fix app.py"}], _read_turn("r1", "src/app.py", 20000)]
    steps += [_bash_turn(f"b{i}", 3000) for i in range(5)]
    for i in range(3):
        old = f"def handler_{i}(request):\n    return compute(request, flag={i})\n"
        steps += [[_tu(f"f{i}", "Edit", {"file_path": "src/app.py", "old_string": old,
                                         "new_string": old.replace("flag", "mode")}),
                   _tr(f"f{i}", "<tool_use_error>String to replace not found in file.</tool_use_error>",
                       is_error=True)]]
    steps += [_edit_turn("e1", "src/app.py")]
    rs = RescueState(tmp_path / ".ctx-session-reads" / "proxy", 0.0, break_even=True, clock=_Clock())
    _replay(rs, steps, ttl=None)
    assert rs.last_epoch == "cold" and "r1" in rs._elide_ids


def test_positions_match_the_layouts():
    from ctx.rescue import _cumpos, _layout

    msgs: list[dict] = [{"role": "user", "content": "go"}]
    msgs += [{"role": "assistant", "content": [
        {"type": "text", "text": "two reads"},
        {"type": "tool_use", "id": "a", "name": "Read", "input": {}},
        {"type": "tool_use", "id": "b", "name": "Read", "input": {}}]}]
    msgs += [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "a", "content": "x"},
        {"type": "tool_result", "tool_use_id": "b", "content": "y"},
        {"type": "text", "text": "and"}]}]
    msgs += [{"role": "assistant", "content": []}, {"role": "user", "content": ["odd"]}]
    assert _cumpos(msgs) == _layout(msgs, set(), set()).cumpos == [0, 1, 3, 5, 6, 7]


_MEDIA = {
    "image": {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
    "citations": {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "notes"},
                  "citations": {"enabled": True}},
}


@pytest.mark.parametrize("change", ["output_config", "speed", *sorted(_MEDIA)])
def test_an_effort_speed_or_media_change_leaves_no_cache_entry(tmp_path, change):
    """Effort (``output_config``), ``speed``, adding an image anywhere in the
    prompt and toggling citations invalidate every message cache entry too, so
    the request after the change wrote the whole conversation, and a cut
    before its end reads nothing."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    before = {"output_config": {"effort": "high"}} if change == "output_config" else {}
    after = {"output_config": {"effort": "low"}, "speed": "fast"}.get(change)
    after = {change: after} if after is not None else {}
    msgs = [{"role": "user", "content": "refactor this repo"}]
    rs.maybe_rescue(_with(_body(msgs), **before), 10.0)
    for i in range(8):
        clock.t += 5
        msgs = msgs + _bash_turn(f"b{i}", 20000)
        rs.maybe_rescue(_with(_body(msgs), **before), 10.0)
    results = [{"type": "tool_result", "tool_use_id": "r1", "content": "# src/app.py\n" + "line = 1\n" * 2222},
               {"type": "tool_result", "tool_use_id": "lb", "content": "ok"}]
    if change in _MEDIA:
        results.append(_MEDIA[change])
    msgs = msgs + [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "src/app.py"}},
            {"type": "tool_use", "id": "lb", "name": "Bash", "input": {"command": "ls"}}]},
        {"role": "user", "content": results},
    ]
    clock.t += 5
    rs.maybe_rescue(_with(_body(msgs), **after), 10.0)
    msgs = msgs + _edit_turn("e1", "src/app.py")
    clock.t += 5
    _, n = rs.maybe_rescue(_with(_body(msgs), **after), 10.0)
    assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids


def _at(rs, clock, msgs, t, body=None):
    """Send ``msgs`` at time ``t``; the epoch it opened, if any."""
    clock.t = t
    rs.maybe_rescue(body if body is not None else _body(msgs), None)
    return rs.last_epoch


def test_a_guessed_read_does_not_keep_an_older_entry_alive(tmp_path):
    """Two subagents given the same prompt share a key. A's shallow epoch
    forgets B's entries past its cut, so B's next request is unseen and is
    taken to read its previous request's entry, not B's older tracked one
    (end 13). That one must not count as surely read: seven minutes after its
    last real use it has expired, and a cut just past it rewrites B's whole
    prefix."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    first = [{"role": "user", "content": "investigate the failing build"}]
    b = list(first)
    for i in range(6):
        b = b + _bash_turn(f"b{i}", 40000)
        _at(rs, clock, b, -280.0 + 20 * i)
    _at(rs, clock, b, 0.0)
    b = b + _read_turn("r1", "src/app.py", 12000)
    _at(rs, clock, b, 100.0)
    a = list(first)
    for i in range(6):
        a = a + _bash_turn(f"a{i}", 300)
        _at(rs, clock, a, 101.0 + i)
    a = a + _read_turn("ra", "src/other.py", 12000)
    _at(rs, clock, a, 110.0)
    a = a + _edit_turn("ea", "src/other.py")
    assert _at(rs, clock, a, 150.0) is not None and "ra" in rs._elide_ids
    b = b + _bash_turn("b6", 300)
    _at(rs, clock, b, 230.0)
    b = b + _edit_turn("e1", "src/app.py")
    assert _at(rs, clock, b, 465.0) is None and "r1" not in rs._elide_ids


def _two_reads_session() -> list[dict]:
    m = [{"role": "user", "content": "task"}]
    m += [_tu("t1", "Bash", {"command": "x"}), _tr("t1", "o" * 300)]
    m += [_tu("t3", "Read", {"file_path": "/w/x.py"}), _tr("t3", "# x\n" + "line = 1\n" * 3000)]
    m += [_tu("t5", "Bash", {"command": "big"}), _tr("t5", "B" * 40000)]
    m += [_tu("t7", "Read", {"file_path": "/w/y.py"}), _tr("t7", "# y\n" + "line = 1\n" * 700)]
    m += [_tu("t9", "Edit", {"file_path": "/w/x.py", "old_string": "line = 1", "new_string": "line = 2"}),
          _tr("t9", "Edited /w/x.py")]
    m += [_tu("t11", "Bash", {"command": "z"}), _tr("t11", "o" * 300)]
    m += [_tu("t13", "Edit", {"file_path": "/w/y.py", "old_string": "line = 1", "new_string": "line = 2"}),
          _tr("t13", "Edited /w/y.py")]
    return m


@pytest.mark.parametrize("other", ["claude-sonnet-5-5", "claude-opus-5-5"])
def test_an_epoch_under_another_model_forgets_this_models_entries(tmp_path, other):
    """One transcript sent under two models (a plan step under a second one):
    an epoch under either freezes ids the other's requests stub too, so the
    other's entries past its cut are gone as well, and a cut just past them is
    not priced as reading them. Either way the same epochs open."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    m = _two_reads_session()
    for n in (1, 3, 5, 7, 9):
        clock.t += 5
        rs.maybe_rescue(_body(m[:n]), 10.0)
    clock.t += 5
    out, _ = rs.maybe_rescue(_body(m[:11], model=other), 95.0)
    assert rs.last_epoch == "ceiling" and _stubbed(out) == {"t3"}
    for n in (13, 15):
        clock.t += 5
        out, _ = rs.maybe_rescue(_body(m[:n]), 10.0)
        assert rs.last_epoch is None and _stubbed(out) == {"t3"}


def test_a_request_that_caches_no_message_is_priced_by_its_transcripts_cache(tmp_path):
    """A request without a message breakpoint (a side request) reads nothing
    itself, but its transcript's previous request cached, so its next cached
    request pays for a cut: a deep dead Read is not free to elide."""
    from ctx.rescue import RescueState

    m = [{"role": "user", "content": "task"}]
    m += [_tu("t1", "Read", {"file_path": "/w/x.py"}), _tr("t1", "# x\n" + "line = 1\n" * 700)]
    m += [_tu("t3", "Bash", {"command": "big"}), _tr("t3", "B" * 40000)]
    m += [_tu("t5", "Edit", {"file_path": "/w/x.py", "old_string": "line = 1", "new_string": "line = 2"}),
          _tr("t5", "Edited /w/x.py")]
    m += [_tu("t7", "Bash", {"command": "y"}), _tr("t7", "o" * 300)]
    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    for n in (1, 3, 5):
        clock.t += 5
        rs.maybe_rescue(_body(m[:n]), 10.0)
    clock.t += 5
    out, _ = rs.maybe_rescue(_body(m[:7], ttl=None), 10.0)
    assert rs.last_epoch is None and not _stubbed(out)
    clock.t += 5
    out, _ = rs.maybe_rescue(_body(m[:9]), 10.0)
    assert rs.last_epoch is None and not _stubbed(out)


def test_an_unseen_request_that_caches_no_message_is_taken_to_follow_a_cached_one(tmp_path):
    """A proxy restarted under a running session cannot tell whether the
    transcript's earlier requests cached: a request that caches no message is
    priced as warm until the transcript's cache is known (here, from its
    first message on), and then as cold."""
    from ctx.rescue import RescueState

    clock = _Clock()
    steps = [*_deep_read_session(), _edit_turn("e1", "src/app.py")]
    msgs = [m for s in steps for m in s]
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += 5
    _, n = rs.maybe_rescue(_body(msgs, ttl=None), 10.0)
    assert rs.last_epoch is None and n == 0
    clock.t += 5
    _, n = rs.maybe_rescue(_body(msgs + _bash_turn("next"), ttl=None), 10.0)
    assert rs.last_epoch is None and n == 0
    fresh = RescueState(tmp_path / "fresh", 70.0, break_even=True, clock=clock)
    _replay(fresh, steps, ttl=None, clock=clock)
    assert fresh.last_epoch == "cold" and "r1" in fresh._elide_ids


def test_a_long_running_proxy_knows_a_never_cached_transcripts_cache(tmp_path):
    """Once the proxy has run longer than any cache entry lives, nothing it
    did not see written can still live: a transcript that caches no message
    is then priced as cold, even one it first saw part way through."""
    from ctx.rescue import RescueState

    clock = _Clock()
    steps = [*_deep_read_session(), _edit_turn("e1", "src/app.py")]
    msgs = [m for s in steps for m in s]
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += 3700
    _, n = rs.maybe_rescue(_body(msgs[:-2], ttl=None), 10.0)
    assert rs.last_epoch is None and n == 0
    clock.t += 5
    _, n = rs.maybe_rescue(_body(msgs, ttl=None), 10.0)
    assert rs.last_epoch == "cold" and "r1" in rs._elide_ids


def _last_two_marked(msgs: list[dict]) -> bytes:
    """A client that marks the last block of its last two messages."""
    msgs = json.loads(json.dumps(msgs))
    for m in msgs[-2:]:
        if isinstance(m["content"], str):
            m["content"] = [{"type": "text", "text": m["content"]}]
        m["content"][-1]["cache_control"] = {"type": "ephemeral"}
    return json.dumps({"model": MODEL, "messages": msgs}).encode()


def test_an_entry_read_from_an_earlier_breakpoint_counts_as_cached(tmp_path):
    """The new user message holds 22 blocks, so the previous request's entry
    (end n-2) is more than 20 positions before the request's end, but one
    position before its other breakpoint (end n-1), which reads it. A deep cut
    that rewrites that warm prefix is not free."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    msgs = [{"role": "user", "content": "refactor app.py"}]
    steps = [_read_turn("r1", "src/app.py", 8000)]
    steps += [_bash_turn(f"b{i}", 30000) for i in range(12)]
    steps += [_edit_turn("e1", "src/app.py")]
    for step in steps:
        clock.t += 5
        msgs = msgs + step
        rs.maybe_rescue(_last_two_marked(msgs), None)
    assert rs.last_epoch is None
    msgs = msgs + [{"role": "assistant", "content": [{"type": "text", "text": "Edited. Anything else?"}]},
                   {"role": "user", "content": [{"type": "text", "text": f"note {j}"} for j in range(22)]}]
    clock.t += 5
    _, n = rs.maybe_rescue(_last_two_marked(msgs), None)
    assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids


def test_an_hour_long_entry_does_not_keep_five_minute_ones_alive(tmp_path):
    """A read through an hour-long breakpoint on the first message refreshes
    only that entry for an hour. After ten idle minutes every five-minute
    entry is gone, so a deep dead Read goes: everything past the first
    message is written again anyway."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    msgs = [{"role": "user", "content": "summarize the attached spec\n" + "spec " * 20000}]
    rs.maybe_rescue(_first_marked_1h(_body(msgs)), None)
    steps = [_read_turn("r1", "src/app.py", 8000)] + [_bash_turn(f"b{i}", 8000) for i in range(12)]
    steps += [_edit_turn("e1", "src/app.py")]
    for step in steps:
        clock.t += 5
        msgs = msgs + step
        rs.maybe_rescue(_first_marked_1h(_body(msgs)), None)
    assert rs.last_epoch is None
    clock.t += 600
    msgs = msgs + _bash_turn("after")
    rs.maybe_rescue(_first_marked_1h(_body(msgs)), None)
    assert rs.last_epoch == "break_even" and "r1" in rs._elide_ids


def test_entries_of_two_transcripts_ending_in_the_same_message_stay_apart(tmp_path):
    """Two subagents with the same first message whose fourth message is the
    same short reply ("continue"): B's entry ending there is not A's, which
    expired long before. A cut just past it in A rewrites A's whole prefix."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    first = [{"role": "user", "content": "look at the logs"}]

    def head(tag: str, size: int) -> list[dict]:
        return first + [_tu(f"{tag}0", "Bash", {"command": "cat log"}), _tr(f"{tag}0", "log " * size),
                        {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
                        {"role": "user", "content": "continue"}]

    a = head("a", 100000)
    _at(rs, clock, a[:3], 0.0)
    _at(rs, clock, a, 5.0)
    a = a + _read_turn("r1", "src/app.py", 12000)
    _at(rs, clock, a, 10.0)
    for i in range(3):
        a = a + _bash_turn(f"ab{i}", 300)
        _at(rs, clock, a, 20.0 + i)
    a = a + _bash_turn("ab3", 300)
    _at(rs, clock, a, 200.0)
    b = head("b", 300)
    _at(rs, clock, b[:3], 280.0)
    _at(rs, clock, b, 290.0)
    a = a + _edit_turn("e1", "src/app.py")
    assert _at(rs, clock, a, 400.0) is None and "r1" not in rs._elide_ids


def test_cache_lifetimes_run_on_a_clock_that_counts_sleep(tmp_path):
    """The API's cache entries expire in real time, also while the machine
    sleeps; ``time.monotonic`` stops during a suspend on Linux and macOS, so
    after a lid is closed expired entries would still count as alive."""
    import sys
    import time

    from ctx import rescue
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 70.0, break_even=True)
    assert rs._clock is rescue._CACHE_CLOCK
    if sys.platform.startswith("linux"):
        assert abs(rs._clock() - time.clock_gettime(time.CLOCK_BOOTTIME)) < 1.0


def test_the_gap_watch_counts_a_pause_the_monotonic_clock_missed():
    """Where the monotonic clock may stop while the machine sleeps, a jump of
    the wall clock past it (a suspend, or the clock set forward) is counted;
    the wall clock set back is not."""
    from ctx.rescue import _GapWatch

    t = {"mono": 100.0, "wall": 5000.0}
    watch = _GapWatch(lambda: t["mono"], lambda: t["wall"])
    assert watch() == 0
    t["mono"] += 10
    t["wall"] += 10
    assert watch() == 0
    t["mono"] += 5  # a 30-minute suspend: the wall clock ran on
    t["wall"] += 1805
    assert watch() == 1
    t["mono"] += 1
    t["wall"] += 1
    assert watch() == 1
    t["mono"] += 1
    t["wall"] -= 600
    assert watch() == 1


def test_after_a_gap_no_entry_counts_as_surely_alive(tmp_path):
    """The monotonic clock may have missed a suspend: an entry it counts as
    surely alive may have died, so a cut that pays only by reading it waits.
    An entry may still live, so the request is not cold either."""
    from ctx.rescue import RescueState

    gaps = {"n": 0}
    for gap, fires in ((False, True), (True, False)):
        clock = _Clock()
        rs = RescueState(tmp_path / str(gap), 70.0, break_even=True, clock=clock, gaps=lambda: gaps["n"])
        steps = _shallow_read_steps()
        _replay(rs, steps[:-1], clock=clock)
        if gap:
            gaps["n"] += 1
        clock.t += 5
        msgs = [m for st in steps for m in st]
        _, n = rs.maybe_rescue(_body(msgs), 10.0)
        if fires:
            assert rs.last_epoch == "break_even" and "r1" in rs._elide_ids
        else:
            assert rs.last_epoch is None and n == 0


def _marked(msgs: list[dict], *at: int, ttl: dict | None = None) -> bytes:
    """A request with a breakpoint on the last block of each message index in
    ``at`` (negative from the end), and none if ``at`` is empty."""
    msgs = json.loads(json.dumps(msgs))
    for i in at:
        m = msgs[i]
        if isinstance(m["content"], str):
            m["content"] = [{"type": "text", "text": m["content"]}]
        m["content"][-1]["cache_control"] = dict(ttl or {"type": "ephemeral"})
    return json.dumps({"model": MODEL, "messages": msgs}).encode()


def _audit_session() -> list[dict]:
    b = [{"role": "user", "content": "audit the repo"}] + _read_turn("br", "/w/b.py", 27000)
    for i in range(30):
        b = b + [_tu(f"bb{i}", "Bash", {"command": "x"}), _tr(f"bb{i}", "B" * 8000)]
    return b


def test_an_evicted_entry_keeps_a_transcript_unknown_after_a_side_request(tmp_path):
    """A request that caches no message notes its transcript as known, but
    then four siblings with the same prompt evict the transcript's entries
    while they live. Its next cached request must not be priced as cold."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    b = _audit_session()
    for k in range(3, len(b) + 1, 2):
        clock.t += 1
        rs.maybe_rescue(_marked(b[:k], -1), None)
    b = b + [{"role": "assistant", "content": "Checked."}, {"role": "user", "content": "go on"}]
    clock.t += 1
    rs.maybe_rescue(_marked(b), None)
    sib = {s: [b[0]] for s in "wxyz"}
    for r in range(5):
        for s in "wxyz":
            sib[s] = sib[s] + [_tu(f"{s}{r}", "Bash", {"command": "ls"}), _tr(f"{s}{r}", "f " * 100)]
            clock.t += 0.2
            rs.maybe_rescue(_marked(sib[s], -2, -1), None)
    b = b + _edit_turn("be", "/w/b.py")
    clock.t += 1
    _, n = rs.maybe_rescue(_marked(b, -1), None)
    assert rs.last_epoch is None and n == 0 and "br" not in rs._elide_ids


def test_a_siblings_epoch_on_a_settled_proxy_leaves_a_warm_transcript_warm(tmp_path):
    """On a proxy up for over an hour, a sibling's shallow epoch forgets this
    transcript's live entries; a request that caches no message follows. Its
    next cached request reads its entry from ten seconds before, so its deep
    dead Read is not free to elide."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    clock.t += 4000
    b = _audit_session()
    a = [b[0]] + _read_turn("ar", "/w/a.py", 27000)
    for k in range(3, len(b) + 1, 2):
        clock.t += 5
        rs.maybe_rescue(_marked(b[:k], -1), None)
    clock.t += 5
    rs.maybe_rescue(_marked(a, -1), None)
    a = a + _edit_turn("ae", "/w/a.py")
    clock.t += 5
    rs.maybe_rescue(_marked(a, -1), None)
    assert rs.last_epoch is not None and "ar" in rs._elide_ids
    b = b + [{"role": "assistant", "content": "Checked."}, {"role": "user", "content": "go on"}]
    clock.t += 5
    rs.maybe_rescue(_marked(b), None)
    b = b + _edit_turn("be", "/w/b.py")
    clock.t += 5
    _, n = rs.maybe_rescue(_marked(b, -1), None)
    assert rs.last_epoch is None and n == 0 and "br" not in rs._elide_ids


def test_an_evicted_hour_long_entry_is_not_taken_for_dead(tmp_path):
    """The client marks its latest prompt for an hour and the last block for
    five minutes. Busy siblings evict the hour-long entry but not the newer
    five-minute ones; after a pause those have expired, but the hour-long one
    lives, so the transcript is not cold."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    t = [{"role": "user", "content": "refactor app.py"}] + _read_turn("r1", "src/app.py", 8000)
    for i in range(10):
        t = t + _bash_turn(f"b{i}", 8000)
    t = t + _edit_turn("e1", "src/app.py")
    t = t + [{"role": "assistant", "content": "Done."}, {"role": "user", "content": "now the tests " + "x" * 400}]
    k = len(t)
    for i in range(30):
        t = t + _bash_turn(f"c{i}", 2000)

    def body(msgs: list[dict]) -> bytes:
        doc = json.loads(_marked(msgs, -1))
        m = doc["messages"][k - 1]
        if isinstance(m["content"], str):
            m["content"] = [{"type": "text", "text": m["content"]}]
        m["content"][-1]["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
        return json.dumps(doc).encode()

    for j in range(k, len(t) + 1, 2):
        clock.t += 3
        rs.maybe_rescue(body(t[:j]), None)
    for s in range(26):
        clock.t += 1
        rs.maybe_rescue(_marked([t[0], {"role": "assistant", "content": f"sib {s}"},
                                 {"role": "user", "content": f"go {s}"}], -1), None)
    clock.t += 400
    rs.maybe_rescue(body(t + _bash_turn("after", 300)), None)
    assert rs.last_epoch is None and "r1" not in rs._elide_ids


def _screenshot_session() -> list[list[dict]]:
    img = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo" + "A" * 60000}}]
    steps = [[{"role": "user", "content": "build the page from this design spec\n" + "spec " * 80000}]]
    steps += [[_tu(f"b{i}", "Bash", {"command": "x"}), _tr(f"b{i}", "ok")] for i in range(44)]
    steps.append([_tu("s1", "mcp__playwright__browser_take_screenshot", {}), _tr("s1", img)])
    steps += [[_tu(f"a{i}", "Bash", {"command": "x"}), _tr(f"a{i}", "ok")] for i in range(7)]
    return steps


def test_a_warm_epoch_never_stubs_an_image(tmp_path):
    """Removing an image from the prompt invalidates every message entry, so
    an epoch that stubs one is not priced from its cut: while the cache is
    warm, an old screenshot waits for a cold cache or the ceiling."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 20.0, break_even=True, clock=clock)
    msgs: list[dict] = []
    for step in _screenshot_session():
        clock.t += 5
        msgs = msgs + step
        rs.maybe_rescue(_first_marked_1h(_body(msgs)), 30.0)
        assert "s1" not in rs._elide_ids
    clock.t += 5
    rs.maybe_rescue(_first_marked_1h(_body(msgs)), 40.0)
    assert rs.last_epoch == "ceiling" and "s1" in rs._elide_ids


def test_an_image_sent_as_a_stub_does_not_count_in_the_fingerprint():
    """The API sees the stub, not the image: two transcripts whose prompts
    hold the same images as sent share their cache entries."""
    from ctx.rescue import _cache_view

    msgs = [m for s in _screenshot_session() for m in s]
    doc = json.loads(_body(msgs))
    plain = json.loads(json.dumps(doc))
    for m in plain["messages"]:
        for b in m["content"] if isinstance(m["content"], list) else []:
            if b.get("tool_use_id") == "s1":
                b["content"] = "stub"

    def stub(kind, tid, block):
        return ("stub", None) if kind == "r" and tid == "s1" else None

    stubbed = _cache_view(doc, doc["messages"], stub)
    assert stubbed.prefix == _cache_view(plain, plain["messages"]).prefix
    assert stubbed.prefix != _cache_view(doc, doc["messages"]).prefix
    assert _cache_view(doc, doc["messages"], lambda *_: None).prefix == _cache_view(doc, doc["messages"]).prefix


def test_a_request_that_caches_no_message_counts_an_entry_marked_far_back(tmp_path):
    """The client keeps an hour-long breakpoint on a pasted spec. After ten
    idle minutes only that entry lives; a request that caches no message is
    priced as the transcript's next cached request, which reads it, so a dead
    Read before the spec is not free to elide."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    msgs = [{"role": "user", "content": "port app.py"}] + _read_turn("r1", "/w/app.py", 27000)
    msgs += [{"role": "assistant", "content": "Read it. Next?"},
             {"role": "user", "content": "here is the spec\n" + "spec " * 100000}]
    k = len(msgs)

    def body(m: list[dict]) -> bytes:
        doc = json.loads(_body(m))
        spec = doc["messages"][k - 1]
        if isinstance(spec["content"], str):
            spec["content"] = [{"type": "text", "text": spec["content"]}]
        spec["content"][-1]["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
        return json.dumps(doc).encode()

    clock.t += 5
    rs.maybe_rescue(_body(msgs[:1]), None)
    clock.t += 5
    rs.maybe_rescue(_body(msgs[:3]), None)
    clock.t += 5
    rs.maybe_rescue(body(msgs), None)
    for i in range(25):
        msgs = msgs + [_tu(f"b{i}", "Bash", {"command": "x"}), _tr(f"b{i}", "ok " * 40)]
        clock.t += 5
        rs.maybe_rescue(body(msgs), None)
    msgs = msgs + _edit_turn("e1", "/w/app.py")
    clock.t += 5
    rs.maybe_rescue(body(msgs), None)
    assert rs.last_epoch is None
    clock.t += 600
    msgs = msgs + [{"role": "assistant", "content": "Done."}, {"role": "user", "content": "anything else?"}]
    _, n = rs.maybe_rescue(_body(msgs, ttl=None), None)
    assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids


def test_an_unseen_request_that_caches_no_message_is_priced_at_the_hour_write(tmp_path):
    """Nothing tells how long the transcript's next cached request writes for,
    so the write is priced at the hour-long price: a cut that pays at the
    five-minute price but not at the hour-long one waits."""
    from ctx.rescue import RescueState, _layout, break_even_cut

    m = [{"role": "user", "content": "port app.py"}] + _read_turn("r1", "/w/app.py", 81000)
    for i in range(50):
        m += [_tu(f"b{i}", "Bash", {"command": "x"}), _tr(f"b{i}", "ok")]
    m += [_tu("big", "Bash", {"command": "cat log"}), _tr("big", "L" * 120000)]
    m += _edit_turn("e1", "/w/app.py")
    lay = _layout(m, set(), set())
    n, d = len(m), lay.tr_at["r1"][1]
    assert break_even_cut(lay.tokens, lay.cumpos, [n - 2], {2: d}, ratio=25.0, horizon=50, reusable=[n - 2])
    assert break_even_cut(lay.tokens, lay.cumpos, [n - 2], {2: d}, ratio=40.0, horizon=50, reusable=[n - 2]) is None
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=_Clock())
    _, k = rs.maybe_rescue(_body(m, ttl=None), None)
    assert rs.last_epoch is None and k == 0


def _screenshot_then_read() -> list[list[dict]]:
    return _screenshot_session() + [_read_turn("r9", "/w/page.html", 20000)]


def test_the_request_that_stubs_an_image_records_what_it_sends(tmp_path):
    """Stubbing an image changes what every message entry depends on, so the
    ceiling's request reads none of the entries written since the image came,
    and writes its own under the prompt as sent, which the next request sends
    too: after a pause, that transcript's cache is known and cold. (Entries
    written before the image came are under that prompt too.)"""
    from ctx.rescue import RescueState, _cache_view

    clock = _Clock()
    rs = RescueState(tmp_path, 20.0, break_even=True, clock=clock)
    msgs: list[dict] = []
    for step in _screenshot_then_read():
        clock.t += 5
        msgs = msgs + step
        rs.maybe_rescue(_body(msgs), 10.0)
        assert rs.last_epoch is None
    clock.t += 5
    rs.maybe_rescue(_body(msgs), 40.0)
    assert rs.last_epoch == "ceiling" and "s1" in rs._elide_ids and "r9" not in rs._elide_ids
    (track,) = rs._convs.values()
    later = msgs + _edit_turn("e9", "/w/page.html")
    doc = json.loads(_body(later))
    view = _cache_view(doc, doc["messages"], rs._sent(doc["messages"]))
    shot = next(i for i, m in enumerate(msgs, 1) if any(
        isinstance(b, dict) and b.get("tool_use_id") == "s1" for b in m["content"] if isinstance(m["content"], list)))
    mine = track.mine(view)
    assert len(msgs) in mine and not [e for e in mine if shot <= e < len(msgs)]
    clock.t += 600
    rs.maybe_rescue(_body(later), 10.0)
    assert rs.last_epoch == "cold" and "r9" in rs._elide_ids


def test_a_cold_epoch_that_stubs_an_image_records_what_it_sends(tmp_path):
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 20.0, break_even=True, clock=clock)
    msgs: list[dict] = []
    for step in _screenshot_then_read():
        clock.t += 5
        msgs = msgs + step
        rs.maybe_rescue(_body(msgs), 10.0)
    clock.t += 600
    msgs = msgs + _bash_turn("z", 300)
    rs.maybe_rescue(_body(msgs), 25.0)
    assert rs.last_epoch == "cold" and "s1" in rs._elide_ids and "r9" not in rs._elide_ids
    clock.t += 600
    msgs = msgs + _edit_turn("e9", "/w/page.html")
    rs.maybe_rescue(_body(msgs), 10.0)
    assert rs.last_epoch == "cold" and "r9" in rs._elide_ids


def test_a_request_that_caches_no_message_opens_no_warm_epoch(tmp_path):
    """It reads and writes no message entry, so a cut costs whatever the
    transcript's next cached request pays, if one ever comes: while entries
    may live, it opens no epoch, even one that would pay. The next cached
    request weighs the same cut as any other."""
    from ctx.rescue import RescueState

    m = [{"role": "user", "content": "port app.py"}] + _read_turn("r1", "/w/app.py", 81000)
    for i in range(50):
        m += [_tu(f"b{i}", "Bash", {"command": "x"}), _tr(f"b{i}", "ok")]
    m += [_tu("big", "Bash", {"command": "cat log"}), _tr("big", "L" * 120000)]
    m += _edit_turn("e1", "/w/app.py")
    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    rs.maybe_rescue(_body(m[:-2]), None)
    assert rs.last_epoch is None
    clock.t += 5
    _, n = rs.maybe_rescue(_body(m, ttl=None), None)
    assert rs.last_epoch is None and n == 0
    clock.t += 5
    rs.maybe_rescue(_body(m), None)
    assert rs.last_epoch == "break_even" and "r1" in rs._elide_ids


def _bash_transcript(turns: int = 40) -> list[dict]:
    t = [{"role": "user", "content": "go"}]
    for i in range(turns):
        t += _bash_turn(f"b{i}", 300)
    return t


def test_entries_that_surely_died_are_dropped_before_a_live_one():
    """Past the cap, a live entry dropped leaves every transcript under the key
    in doubt until the key is quiet; dead ones go first."""
    from ctx.rescue import _ConvTrack

    t = _bash_transcript()
    track = _ConvTrack()
    track.record(_req_view(t[:3], _body(t[:3], ttl="1h")), 0.0)
    for k in range(5, 67, 2):
        track.record(_req_view(t[:k]), 10.0 + k)
    assert len(track.entries) == 32
    track.record(_req_view(t[:69]), 1000.0)
    assert not track.dropped and 3 in track.mine(_req_view(t[:3]))


def test_a_dropped_entry_is_in_doubt_until_the_key_is_quiet():
    """Past the cap, a live hour-long entry is evicted: no transcript under
    the key is vouched for until no entry may live (the hour since the last
    cached request), and the next cached request after that starts afresh."""
    from ctx.rescue import COLD_MARGIN_S, _ConvTrack

    t = _bash_transcript()
    track = _ConvTrack()
    track.record(_req_view(t[:3], _body(t[:3], ttl="1h")), 0.0)
    for k in range(5, 69, 2):
        assert track.vouched(9.0 + k)
        track.record(_req_view(t[:k]), 10.0 + k)
    assert track.dropped and not track.mine(_req_view(t[:3]))
    quiet = 10.0 + 67 + 3600.0 + COLD_MARGIN_S
    assert not track.vouched(quiet - 1.0)
    assert track.vouched(quiet + 1.0)
    track.record(_req_view(t[:71]), quiet + 1.0)
    assert not track.dropped and track.vouched(quiet + 6.0)



def test_a_breakpoint_on_an_entry_the_proxy_never_saw_or_dropped_surely_lives_only_five_minutes():
    """A request's hour-long breakpoint lands on an end where the key holds no
    entry. Where an entry the proxy never saw may sit there (``unseen``), or
    one it dropped while it may live, written with five minutes (``gone``;
    while it cannot tell which, an end it reached), the request may have read
    that entry rather than written one: which lifetime a read keeps is not
    documented, so it surely lives five minutes, and may live the hour.
    Elsewhere (an end where it dropped none, as on a rewound branch, or one
    whose dropped entry was written for an hour or has died) it is surely
    written, for the hour."""
    from ctx.rescue import _ConvTrack

    t = _bash_transcript()
    hour = _req_view(t[:5], _body(t[:5], ttl="1h"))
    at5 = (5, hour.chain[5], hour.prefix)
    track = _ConvTrack()
    track.record(hour, 0.0, unseen={5})
    assert [(x.lo, x.hi) for x in track.entries.values()] == [(300.0, 3600.0)]
    track = _ConvTrack()
    track.record(hour, 0.0)
    assert [(x.lo, x.hi) for x in track.entries.values()] == [(3600.0, 3600.0)]
    md = hour.media
    for kw, top, lo in (({"blind": True}, 7, 300.0), ({"blind": True}, 3, 3600.0),
                        ({"forgot": {hour.prefix: (7, 400.0)}}, 7, 300.0), ({"forgot": {hour.prefix: (4, 400.0)}}, 7, 3600.0),
                        ({"forgot": {hour.prefix: (7, 5.0)}}, 7, 3600.0), ({"forgot": {"another": (7, 400.0)}}, 7, 3600.0),
                        ({}, 7, 3600.0), ({"gone": {at5: (300.0, 400.0, md, 300.0)}}, 7, 300.0),
                        ({"gone": {at5: (300.0, 5.0, md, 300.0)}}, 7, 3600.0),
                        ({"gone": {at5: (3600.0, 400.0, md, 3600.0)}}, 7, 3600.0)):
        track = _ConvTrack(top=top, last=0.0, life=3600.0, dropped=True, **kw)
        track.record(hour, 10.0)
        assert track.dropped and [(x.lo, x.hi) for x in track.entries.values()] == [(lo, 3600.0)]
        assert not track.gone
    # A span folded away (past the sixteen a key keeps) may have held an entry
    # at any end it reached: no longer told apart.
    from ctx.rescue import _MAX_HIDDEN_SPANS, _Hidden

    track = _ConvTrack()
    for _ in range(_MAX_HIDDEN_SPANS + 1):
        track._add_span(_Hidden(5, list(hour.chain[:6]), 0.0, True))
    track.hidden.clear()
    track.record(hour, 10.0)
    assert track.blind and [(x.lo, x.hi) for x in track.entries.values()] == [(300.0, 3600.0)]
    # What an eviction remembers: every entry that may live, with the
    # shortest lifetime it surely had; not one that has died.
    track = _ConvTrack()
    five = _req_view(t[:5])
    track.record(five, 0.0)
    track.record(_req_view(t[:3], _body(t[:3], ttl="1h")), 0.0)
    for key in list(track.entries):
        track._drop(key, track.entries.pop(key), 100.0)
    assert track.dropped and {k: v[0] for k, v in track.gone.items()} == {
        at5: 300.0, (3, hour.chain[3], hour.prefix): 3600.0}
    track = _ConvTrack()
    track.record(five, 0.0)
    track._drop(*track.entries.popitem(), 400.0)
    assert not track.dropped and track.gone == {}


def test_a_dropped_entry_lives_on_while_a_request_may_read_it_by_lookback():
    """Once dropped, an entry is no longer among those a request reads, but a
    request of its prefix on its chain with a breakpoint within the lookback
    after it may still read it, and keep it alive: so its record lives on as
    long as that breakpoint's lifetime. A request under another prefix, on
    another branch, or with no breakpoint that reaches it changes nothing."""
    from ctx.rescue import CACHE_LOOKBACK_POSITIONS, _ConvTrack

    t = _bash_transcript()
    while len(t) < 40:
        t += _bash_turn(f"x{len(t)}")
    five = _req_view(t[:5])
    at5 = (5, five.chain[5], five.prefix)
    branch = t[:4] + [{"role": "user", "content": "start over"}] + t[5:7]
    other = json.dumps(json.loads(_body(t[:7])) | {"tool_choice": {"type": "none"}})
    for later, hi in ((_req_view(t[:7]), 300.0), (_req_view(t[:7], _body(t[:7], ttl="1h")), 3600.0),
                      (_req_view(t[:7], other), None), (_req_view(branch), None),
                      (_req_view(t[:7], _body(t[:7], ttl=None)), None),
                      (_req_view(t[: 5 + CACHE_LOOKBACK_POSITIONS + 2]), None)):
        track = _ConvTrack()
        track.record(five, 0.0)
        track._drop(*track.entries.popitem(), 10.0)
        assert track.gone[at5][:2] == (300.0, 360.0)
        track.record(later, 250.0)
        assert track.gone[at5][1] == (360.0 if hi is None else 250.0 + hi + 60.0)
    # An hour-long entry read by a five-minute breakpoint may be refreshed
    # under its own lifetime.
    track = _ConvTrack()
    track.record(_req_view(t[:5], _body(t[:5], ttl="1h")), 0.0)
    track._drop(*track.entries.popitem(), 10.0)
    track.record(_req_view(t[:7]), 250.0)
    assert track.gone[at5][1] == 250.0 + 3600.0 + 60.0
    # Past its life a record goes, and a later read does not bring it back.
    track = _ConvTrack()
    track.record(five, 0.0)
    track._drop(*track.entries.popitem(), 10.0)
    track.record(_req_view(branch), 300.0)  # the key stays warm
    track.record(_req_view(t[:7]), 400.0)
    assert at5 not in track.gone


@pytest.mark.parametrize("blind", [False, True])
def test_a_breakpoint_exactly_on_a_dropped_entry_keeps_what_it_may_live(blind):
    """An hour-long entry is dropped while it lives. A five-minute request of
    its prefix with a breakpoint exactly on its end may have read it rather
    than written it: tracked again, it surely lives only five minutes, but it
    may live the hour it was written for from this read (a read refreshes it
    under its own lifetime or the breakpoint's, and never shortens it), also
    where the key folded a span (any end it reached may hold one it never
    saw). Dropped again, its record keeps the longer of what each knew."""
    from ctx.rescue import COLD_MARGIN_S, _ConvTrack, _Entry

    t = _bash_transcript()
    hour = _req_view(t[:5], _body(t[:5], ttl="1h"))
    at5 = (5, hour.chain[5], hour.prefix)
    track = _ConvTrack()
    track.record(hour, 0.0)
    track._drop(at5, track.entries.pop(at5), 10.0)
    assert track.gone[at5] == (3600.0, 3660.0, hour.media, 3600.0)
    track.blind = blind
    track.record(_req_view(t[:5]), 250.0)
    assert at5 not in track.gone
    entry = track.entries[at5]
    assert (entry.surely, entry.lo, entry.hi) == (250.0, 300.0, 3600.0)
    assert 5 in track.live(_req_view(t[:7]), 250.0 + 3600.0)
    track._drop(at5, track.entries.pop(at5), 700.0)
    assert track.gone[at5] == (300.0, 250.0 + 3600.0 + COLD_MARGIN_S, hour.media, 3600.0)
    # A record that may still live is merged, never overwritten by a shorter one.
    track._drop(at5, _Entry(800.0, 800.0, 300.0, 300.0, hour.media), 900.0)
    assert track.gone[at5] == (300.0, 250.0 + 3600.0 + COLD_MARGIN_S, hour.media, 3600.0)


@pytest.mark.parametrize("offset", [0, 2])
def test_a_side_questions_dropped_entry_read_at_its_end_still_bounds_the_cut(tmp_path, offset):
    """A side question (``tool_choice`` none, another fingerprint) on the
    main transcript writes an hour-long entry at the end of a big Read;
    thirty-four others sharing its first message push it out of the entries
    the key keeps. A five-minute side question with its breakpoint exactly on
    that entry (or two messages after it) may have read it, so it may live
    the hour. The main session's Edit makes the Read dead: a cut below the
    entry would kill it, so none is taken."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    say = lambda a, u: [{"role": "assistant", "content": a}, {"role": "user", "content": u}]
    side = lambda msgs, ttl: json.dumps(json.loads(_body(msgs, ttl=ttl)) | {"tool_choice": {"type": "none"}}).encode()
    first = {"role": "user", "content": "Shared task prompt. " + "ctx " * 400}
    t1 = [first] + _read_turn("r1", "/a.py", 40_000)
    t0 = clock.t
    rs.maybe_rescue(_body(t1), None)
    clock.t = t0 + 1
    rs.maybe_rescue(side(t1, "1h"), None)
    for i in range(34):
        clock.t += 1
        rs.maybe_rescue(side([first] + _bash_turn(f"s{i}"), "5m"), None)
    track = rs._convs[RescueState._conversation_key({"model": MODEL}, t1)]
    e = _req_view(t1, side(t1, "1h"))
    assert (3, e.chain[3], e.prefix) in track.gone and (3, e.chain[3], e.prefix) not in track.entries
    clock.t = t0 + 100
    rs.maybe_rescue(side(t1 if offset == 0 else t1 + say("noted", "and?"), "5m"), None)
    clock.t = t0 + 500
    out, _ = rs.maybe_rescue(_body(t1 + _edit_turn("e1", "/a.py") + say("hmm", "continue") + say("ok", "go")), None)
    assert (rs.last_epoch, _stubbed(out)) == (None, set())
    rs.close()


def test_forgotten_dropped_entries_are_pruned_and_bounded_in_prefixes(monkeypatch):
    """Past the entries a key remembers having dropped, the newest end of
    those forgotten is kept per prefix until none could live; those that
    cannot are pruned as dropped ones are, so a client whose prefix changes
    on every request does not grow them without bound. Past the prefixes
    kept, the oldest fold into one that counts under every prefix: a
    breakpoint there under any prefix may have read one (five minutes)."""
    import ctx.rescue as R
    from ctx.rescue import _ANY_PREFIX, _ConvTrack, _Entry

    monkeypatch.setattr(R, "_MAX_GONE", 4)
    monkeypatch.setattr(R, "_MAX_FORGOT_PREFIXES", 3)
    track = _ConvTrack()
    for i in range(12):
        track._drop((i + 1, i, f"p{i}"), _Entry(float(i), float(i), 300.0, 300.0, (0, 0)), float(i))
    assert track.forgot == {"p6": (7, 366.0), "p7": (8, 367.0), _ANY_PREFIX: (6, 365.0)}
    # Past their life they are pruned when the next one is forgotten.
    for i in range(12, 17):
        track._drop((i + 1, i, f"p{i}"), _Entry(1000.0, 1000.0, 300.0, 300.0, (0, 0)), 1000.0)
    assert track.forgot == {"p12": (13, 1360.0)}
    # Folded in, the newest end of any of them counts.
    track.forgot = {"a": (9, 500.0), "b": (2, 500.0), "c": (3, 600.0)}
    track._forget("d", 4, 500.0)
    assert track.forgot == {"c": (3, 600.0), "d": (4, 500.0), _ANY_PREFIX: (9, 500.0)}
    # A breakpoint at an end up to a forgotten one, under any prefix once
    # folded, may have read it: an hour-long one surely lives five minutes.
    t = _bash_transcript()
    view = _req_view(t[:5], _body(t[:5], ttl="1h"))
    for forgot, lo in (({_ANY_PREFIX: (9, 2000.0)}, 300.0), ({_ANY_PREFIX: (4, 2000.0)}, 3600.0), ({}, 3600.0)):
        track = _ConvTrack()
        track.last, track.life, track.forgot = 1490.0, 3600.0, dict(forgot)  # warm, not quiet
        track.record(view, 1500.0)
        assert track.entries[(5, view.chain[5], view.prefix)].lo == lo


def test_a_rewound_branch_of_a_key_in_doubt_counts_on_its_own_new_entries(tmp_path):
    """A long session with hour-long breakpoints drops entries that may live
    (past the 32 a key keeps), so its key is in doubt while it goes on. The
    user rewinds to an early prompt: every entry on the new branch is new,
    written for an hour, though at an end the key reached. A dead Read there,
    after a 420 s permission prompt, is cut where the request reads the
    entry before it, not taken for one that may have died at five minutes."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    say = lambda a, u: [{"role": "assistant", "content": a}, {"role": "user", "content": u}]
    m = [{"role": "user", "content": "refactor the parser " + "context " * 15_000}]
    m += _bash_turn("b0") + say("Step one done.", "now the lexer")
    for i in range(1, 45):
        m += _bash_turn(f"b{i}") + (say(f"step {i} done", f"continue {i}") if i % 9 == 0 else [])
    for k in range(3, len(m) + 1, 2):
        clock.t += 20
        rs.maybe_rescue(_body(m[:k], ttl="1h"), None)
    track = next(iter(rs._convs.values()))
    assert track.dropped and track.top > 40
    b = m[:4] + [{"role": "user", "content": "actually, the lexer first"}]
    for step, wait in ((None, 60), (_read_turn("r1", "/w/lexer.py", 120_000), 15), (_bash_turn("c1"), 10),
                       (_bash_turn("c2"), 10)):
        b += step or []
        clock.t += wait
        rs.maybe_rescue(_body(b, ttl="1h"), None)
        assert rs.last_epoch is None
    b += _edit_turn("e1", "/w/lexer.py")
    clock.t += 420
    out, _ = rs.maybe_rescue(_body(b, ttl="1h"), None)
    assert rs.last_epoch == "break_even" and _stubbed(out) == {"r1"}
    rs.close()


@pytest.mark.parametrize("young", [True, False])
def test_a_transcripts_fresh_span_folded_away_still_bounds_the_cut(tmp_path, young):
    """A plan step under another model writes an hour-long entry at message
    19; the proxy restarts, and the main model's next request is the first it
    sees, so its span stands for that entry. Seventeen transcripts sharing
    the first message (parallel ``claude -p`` runs) each leave a span, and the
    sixteen-span cap folds the transcript's own away: while the proxy is
    young, the cut stays bounded as for a key in doubt, and the dead Read
    below the plan step's entry is not stubbed. Once the proxy has run longer
    than an entry lives, the plan step's has died (another model's requests
    would have come through it), and the cut is taken."""
    from ctx.rescue import _MAX_HIDDEN_SPANS, RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    first = {"role": "user", "content": "run the migration task " + "ctx " * 500}
    say = lambda a, u: [{"role": "assistant", "content": a}, {"role": "user", "content": u}]
    m = [first] + [x for i in range(4) for x in _bash_turn(f"a{i}", 200)]
    m += _read_turn("big", "/w/schema.sql", 400_000)
    m += [x for i in range(4, 7) for x in _bash_turn(f"a{i}", 200)] + say("ok", "plan the rest")
    for n in range(1, len(m) + 1, 2):
        clock.t = 1000.0 + 10 * n
        rs.maybe_rescue(_body(m[:n], ttl="1h", model=_OPUS if n == 19 else MODEL), None)
    m += say("Plan: x.", "go")
    clock.t = 1200.0
    rs.maybe_rescue(_body(m, ttl="1h"), None)
    rs.close()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    m += _bash_turn("a7", 200)
    clock.t = 1400.0
    rs.maybe_rescue(_body(m, ttl="1h"), None)
    rs.note_cache_write({"cache_creation_input_tokens": 200, "cache_creation": {"ephemeral_1h_input_tokens": 200}})
    for i in range(_MAX_HIDDEN_SPANS + 1):
        clock.t = 1410.0 + i
        rs.maybe_rescue(_body([first] + _bash_turn(f"s{i}", 300), ttl="1h"), None)
    m += _edit_turn("e1", "/w/schema.sql")
    clock.t = 1450.0 if young else 1200.0 + _SETTLED
    out, _ = rs.maybe_rescue(_body(m, ttl="1h"), None)
    assert (rs.last_epoch, _stubbed(out)) == ((None, set()) if young else ("break_even", {"big"}))
    rs.close()


@pytest.mark.parametrize("usage", ["wrote", "read", "server-tool", "no-breakdown", "failed"])
def test_a_resumed_sessions_new_prompt_counts_as_written_once_its_response_says_so(tmp_path, usage):
    """``ctx wrap claude --continue`` with hour-long caching: the proxy is
    young, and its first request of the resumed session is the user's new
    prompt, at an end where an entry from before it started may sit, so it
    is recorded as possibly read: five minutes. Its response reports an
    hour-long cache write, so the entry was written, for the hour, and the
    dead Read after a 420 s permission prompt is cut where the request reads
    it. A response that wrote nothing (a retry reading the earlier attempt's
    entry), only a server tool's five-minute write, a write without its
    breakdown by lifetime, or none (a failed request), leaves it at five
    minutes, and the cut waits."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    m = [{"role": "user", "content": "build the feature " + "context " * 12_000}]
    for i in range(20):
        m += _bash_turn(f"p{i}", 2000)
    m += [{"role": "assistant", "content": "Done for today."}, {"role": "user", "content": "now the lexer"}]
    clock.t += 5
    rs.maybe_rescue(_body(m, ttl="1h"), None)
    rs.note_cache_write({
        "wrote": {"cache_creation_input_tokens": 40, "cache_read_input_tokens": 24_000,
                  "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 40}},
        "read": {"cache_creation_input_tokens": 0, "cache_read_input_tokens": 24_040},
        # A server tool's own five-minute write after the results it adds.
        "server-tool": {"cache_creation_input_tokens": 900, "cache_read_input_tokens": 24_040,
                        "cache_creation": {"ephemeral_5m_input_tokens": 900, "ephemeral_1h_input_tokens": 0}},
        "no-breakdown": {"cache_creation_input_tokens": 40, "cache_read_input_tokens": 24_000},
        "failed": {},
    }[usage])
    m += _read_turn("r1", "/w/lexer.py", 120_000)
    clock.t += 20
    rs.maybe_rescue(_body(m, ttl="1h"), None)
    rs.note_cache_write({"cache_creation_input_tokens": 30_000, "cache_creation": {"ephemeral_1h_input_tokens": 30_000}})
    m += _edit_turn("e1", "/w/lexer.py")
    clock.t += 420
    out, _ = rs.maybe_rescue(_body(m, ttl="1h"), None)
    assert (rs.last_epoch, _stubbed(out)) == (("break_even", {"r1"}) if usage == "wrote" else (None, set()))
    rs.close()


def test_a_response_that_lands_after_a_retry_changes_nothing(tmp_path):
    """A request first seen part way through a transcript, under an hour-long
    breakpoint, and its retry under a five-minute one before the first
    response lands: the retry read the first's entry, which then surely lives
    only five minutes. The first's response, reporting the write, comes on
    its own thread last; it no longer speaks for the entry as recorded."""
    import threading

    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    m = _bash_transcript()[:5]
    sent, retried = threading.Event(), threading.Event()

    def first() -> None:
        rs.maybe_rescue(_body(m, ttl="1h"), None)
        sent.set()
        retried.wait(10)
        rs.note_cache_write({"cache_creation_input_tokens": 50, "cache_creation": {"ephemeral_1h_input_tokens": 50}})

    th = threading.Thread(target=first)
    th.start()
    assert sent.wait(10)
    clock.t += 2
    rs.maybe_rescue(_body(m), None)
    retried.set()
    th.join(10)
    (entry,) = next(iter(rs._convs.values())).entries.values()
    assert (entry.surely, entry.lo) == (clock.t, 300.0)
    rs.close()


def test_note_cache_write_ignores_junk_and_requests_it_did_not_see(tmp_path):
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    def hour(n: object) -> dict:
        return {"cache_creation_input_tokens": 5, "cache_creation": {"ephemeral_1h_input_tokens": n}}

    rs.note_cache_write(hour(5))  # no request on this thread yet
    m = _bash_transcript()[:5]  # first seen part way through: its own end may hold an unseen entry
    for junk in (None, [], {"cache_creation_input_tokens": 5}, {"cache_creation": [5]}, hour(True), hour("9"),
                 hour(-3), hour(0), hour(5)):
        clock.t += 1
        rs.maybe_rescue(_body(m, ttl="1h"), None)
        rs.note_cache_write(junk)
        rs.note_cache_write(hour(5))  # one note per request
        (entry,) = next(iter(rs._convs.values())).entries.values()
        assert entry.lo == (3600.0 if junk == hour(5) else 300.0)
    rs.close()


def test_a_retry_after_a_restart_does_not_count_on_the_entry_it_may_have_read(tmp_path):
    """The proxy's first instance relays a session with five-minute
    breakpoints; it restarts, and the session's last request is sent again
    with an hour-long breakpoint: it may only have read the five-minute entry
    there. A Read and an Edit later, after a 400 s pause, that entry may be
    gone, so a cut just past it (the dead Read) would rewrite the large result
    below it: no epoch opens."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    m = [{"role": "user", "content": "port the app"}] + _bash_turn("big", 200_000)
    for i in range(10):
        m += _bash_turn(f"b{i}", 300)
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n]), 10.0)
    rs.close()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += 10
    rs.maybe_rescue(_body(m, ttl="1h"), 10.0)
    m += _read_turn("r1", "/w/f.py", 30_000)
    clock.t += 10
    rs.maybe_rescue(_body(m, ttl="1h"), 10.0)
    m += _edit_turn("e1", "/w/f.py")
    clock.t += 400
    out, _ = rs.maybe_rescue(_body(m, ttl="1h"), 10.0)
    assert rs.last_epoch is None and not _stubbed(out)
    rs.close()


def test_evicting_an_entry_that_surely_died_leaves_no_doubt():
    from ctx.rescue import _ConvTrack

    t = _bash_transcript()
    track = _ConvTrack()
    track.record(_req_view(t[:5]), 0.0)
    for k in range(7, 69, 2):
        track.record(_req_view(t[:3], _body(t[:3], ttl="1h")), 1000.0)  # a rewind, read again
        track.record(_req_view(t[:k]), 1000.0)
    assert len(track.entries) == 32 and all(e != 5 for e, _c, _p in track.entries)
    assert not track.dropped and 3 in track.mine(_req_view(t[:3]))


# ------------------------------------------------------------------ what the tracker drops or never saw
def _spec_port(commands: int) -> list[dict]:
    """A long spec pasted in the first prompt, a Read of app.py, some commands,
    then an Edit of app.py that leaves the Read dead."""
    m = [{"role": "user", "content": "port app.py per this spec\n" + "spec " * 20000}]
    m += _read_turn("r1", "/w/app.py", 27000)
    for i in range(commands):
        m += _bash_turn(f"b{i}", 300)
    m += _edit_turn("e1", "/w/app.py")
    return m


_REPLY = [{"role": "assistant", "content": [{"type": "text", "text": "Edited."}]},
          {"role": "user", "content": "continue"}]


def _warm(rs, clock, m: list[dict]) -> None:
    """Every request before the Edit's caches at its end, five seconds apart."""
    for j in range(1, len(m) - 1, 2):
        clock.t += 5
        rs.maybe_rescue(_body(m[:j]), None)
        assert rs.last_epoch is None


_SIDE = {
    "caches_nothing": lambda m: _body(m, ttl=None),
    "caches_the_prompt": lambda m: _marked(m, 0),
    "caches_the_reads_call": lambda m: _marked(m, 1),
    "caches_the_prompt_for_an_hour": lambda m: _marked(m, 0, ttl={"type": "ephemeral", "ttl": "1h"}),
}


@pytest.mark.parametrize("side", list(_SIDE))
def test_a_request_that_caches_nothing_past_the_cut_does_not_cut_past_its_next_requests_reach(tmp_path, side):
    """The client caches at the end of every request, then sends one right
    after the Edit that caches no message past the Read: none at all, or only
    one on the prompt or on the Read's call. That request writes no entry past
    its last breakpoint; the transcript's next cached request carries the
    reply, so its breakpoint is two messages past the Edit, and from there the
    newest entry before the Read (the one under the spec) is beyond the
    cache's 20-position lookback. Stubbing the Read would have that request
    rewrite the whole conversation, spec and all, which the Read's tokens do
    not pay back: no epoch opens, on the side request or on the next."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    m = _spec_port(8)
    _warm(rs, clock, m)
    clock.t += 5
    out, n = rs.maybe_rescue(_SIDE[side](m), None)
    assert rs.last_epoch is None and n == 0 and _stubbed(out) == set()
    assert "r1" not in rs._elide_ids
    clock.t += 5
    out, n = rs.maybe_rescue(_body(m + _REPLY), None)
    assert rs.last_epoch is None and n == 0 and _stubbed(out) == set()
    assert json.loads(out) == json.loads(_body(m + _REPLY))


def test_the_same_dead_read_goes_when_a_cached_request_can_reach_before_it(tmp_path):
    """The same Read is elided when the request that pays for the cut can read
    the entry under the spec: the request at the Edit caching at its own end,
    or, with two fewer commands, the cached request after the side request."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path / "marked", 0.0, break_even=True, clock=clock)
    m = _spec_port(8)
    _warm(rs, clock, m)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(m), None)
    assert rs.last_epoch == "break_even" and n == 1 and _stubbed(out) == {"r1"}

    clock = _Clock()
    rs = RescueState(tmp_path / "shallow", 0.0, break_even=True, clock=clock)
    m = _spec_port(6)
    _warm(rs, clock, m)
    clock.t += 5
    rs.maybe_rescue(_body(m, ttl=None), None)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(m + _REPLY), None)
    assert "r1" in rs._elide_ids and n == 1 and _stubbed(out) == {"r1"}


def _read_then_edit() -> list[dict]:
    """A prompt with some context, a large Read of a.py, then an Edit of
    a.py that leaves the Read dead two messages back."""
    m = [{"role": "user", "content": [{"type": "text", "text": "task " + "ctx " * 800}]}]
    m += _read_turn("r1", "/w/a.py", 40000)
    m += _edit_turn("e1", "/w/a.py")
    return m


def _cached_read(tmp_path, clock):
    """The request after the Read caches at its end for five minutes."""
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = _read_then_edit()
    clock.t += 5
    _, n = rs.maybe_rescue(_body(m[:3]), None)
    assert rs.last_epoch is None and n == 0
    return rs, m


@pytest.mark.parametrize("ttl,opens", [("5m", True), ("1h", False)])
def test_the_dead_read_pays_back_at_the_five_minute_write_only(tmp_path, ttl, opens):
    """The only entry cached ends just after the Read, so once the Read is a
    stub the request after the Edit finds no entry to read: it writes the
    whole transcript afresh, the prompt and the Read's call included, instead
    of reading the entry and writing only the Edit. At the five-minute write
    price the Read's tokens on the next requests pay that back; at the
    hour-long price they do not."""
    clock = _Clock()
    rs, m = _cached_read(tmp_path, clock)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(m, ttl=ttl), None)
    if opens:
        assert rs.last_epoch == "break_even" and _stubbed(out) == {"r1"}
    else:
        assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids


def test_a_request_that_caches_no_message_does_not_guess_a_five_minute_write(tmp_path):
    """The client cached the Read for five minutes, then sends the Edit's
    request with no cache breakpoint, and then the same messages with an
    hour-long breakpoint at their end. The request without one reads and
    writes no cache entry, so rebuilding the cache after the cut falls to
    the next cached request, whose lifetime nothing tells: here it writes for
    an hour, and at that price the Read does not pay back. The entry after
    the Read is alive, so neither request opens an epoch and the Read
    reaches the API whole."""
    clock = _Clock()
    rs, m = _cached_read(tmp_path, clock)
    clock.t += 5
    out, n = rs.maybe_rescue(_body(m, ttl=None), None)
    assert rs.last_epoch is None and n == 0 and _stubbed(out) == set()
    assert "r1" not in rs._elide_ids
    clock.t += 5
    out, n = rs.maybe_rescue(_body(m, ttl="1h"), None)
    assert rs.last_epoch is None and n == 0 and _stubbed(out) == set()
    assert json.loads(out) == json.loads(_body(m, ttl="1h"))


@pytest.mark.parametrize("forked", [True, False])
def test_a_fork_reading_an_evicted_entry_keeps_its_transcript_warm(tmp_path, forked):
    """Busy siblings with the same prompt evict this transcript's entries.
    Four minutes on, a fork of the transcript reads one of them through the
    lookback, which keeps it alive five more minutes. The transcript goes on
    four minutes after that with an edit that makes its deep Read dead: the
    API still holds that entry, four messages back, and reads it, so the
    cache is warm and the Read is not worth rewriting the conversation for.
    Without the fork nothing under the key was touched for longer than any
    entry lives: the cache is cold and the Read goes for free."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    first = {"role": "user", "content": "refactor app.py"}
    steps = [[first], _read_turn("r1", "src/app.py", 8000)]
    steps += [_bash_turn(f"b{i}", 8000) for i in range(12)]
    t, _ = _replay(rs, steps, pct=None, clock=clock)
    t0 = clock.t  # the request that wrote the entry at the end of t
    t2 = t + _bash_turn("c0", 300)
    clock.t = t0 + 5
    rs.maybe_rescue(_body(t2), None)  # reads that entry, writes its own
    assert rs.last_epoch is None
    sib = {s: [first] for s in "wxyz"}
    for r in range(4):
        for s in "wxyz":
            sib[s] = sib[s] + [_tu(f"{s}{r}", "Bash", {"command": "ls"}), _tr(f"{s}{r}", "f " * 100)]
            clock.t += 0.25
            rs.maybe_rescue(_marked(sib[s], -2, -1), None)
    if forked:
        clock.t = t0 + 240
        rs.maybe_rescue(_body(t + _bash_turn("s0", 300)), None)  # reads the entry at len(t)
    clock.t = t0 + 480
    t3 = t2 + _edit_turn("e1", "src/app.py")
    out, n = rs.maybe_rescue(_body(t3), None)
    if forked:
        assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids
    else:
        assert rs.last_epoch == "cold" and "r1" in rs._elide_ids and "r1" in _stubbed(out)


def _hour_long_phase_then_a_pause(tmp_path, clock, lost: str):
    """The client reads app.py and runs 25 commands, marking an hour. Then the
    proxy loses the conversation: it restarts, or 64 subagents with their own
    prompts push the conversation out of the ones it tracks. Seven minutes
    after the last hour-long request the client runs one more command, now
    marking five minutes. Returns the rescue state and the transcript."""
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    msgs: list[dict] = []
    for step in [[{"role": "user", "content": "refactor app.py"}], _read_turn("r1", "src/app.py")]:
        msgs = msgs + step
        clock.t += 1
        rs.maybe_rescue(_body(msgs, ttl="1h"), None)
    for i in range(25):
        clock.t += 5
        msgs = msgs + _bash_turn(f"b{i}", 4000)
        rs.maybe_rescue(_body(msgs, ttl="1h"), None)
    if lost == "restart":
        rs.close()
        rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    else:
        for k in range(64):
            clock.t += 1
            rs.maybe_rescue(_body([{"role": "user", "content": f"subagent task {k}"}]), None)
    clock.t += 420
    msgs = msgs + _bash_turn("after", 300)
    rs.maybe_rescue(_body(msgs, ttl="5m"), None)
    assert rs.last_epoch is None
    return rs, msgs


@pytest.mark.parametrize("lost", ["restart", "evicted"])
def test_an_hour_long_entry_read_by_an_unseen_request_keeps_the_cache_warm(tmp_path, lost):
    """The client marked an hour, then, after the proxy lost track of the
    conversation, sent a five-minute request seven minutes on. That request
    read the last hour-long entry, which then lives an hour from it, and wrote
    a five-minute one. Its Edit comes 400 s later: the five-minute entry has
    expired, but the hour-long one still serves the request, so the cache is
    warm and the deep dead Read is not worth rewriting 25 commands for."""
    clock = _Clock()
    rs, msgs = _hour_long_phase_then_a_pause(tmp_path, clock, lost)
    clock.t += 400
    body = _body(msgs + _edit_turn("e1", "src/app.py"), ttl="5m")
    out, n = rs.maybe_rescue(body, None)
    assert rs.last_epoch is None and n == 0 and _stubbed(out) == set()
    assert "r1" not in rs._elide_ids
    assert json.loads(out) == json.loads(body)


@pytest.mark.parametrize("lost", ["restart", "evicted"])
def test_the_same_dead_read_goes_once_the_hour_that_read_gave_it_has_passed(tmp_path, lost):
    """The same conversation with the Edit more than an hour after the
    five-minute request: the hour-long entry it read has expired as well, the
    cache holds nothing for the conversation, and rebuilding it without the
    dead Read costs nothing extra."""
    clock = _Clock()
    rs, msgs = _hour_long_phase_then_a_pause(tmp_path, clock, lost)
    clock.t += 3700
    out, n = rs.maybe_rescue(_body(msgs + _edit_turn("e1", "src/app.py"), ttl="5m"), None)
    assert rs.last_epoch == "cold" and n == 1 and _stubbed(out) == {"r1"}
    assert "r1" in rs._elide_ids


@pytest.mark.parametrize(("pause", "opens"), [(310.0, False), (200.0, True)])
def test_an_entry_the_unseen_guess_lands_on_is_not_made_surely_alive(tmp_path, pause, opens):
    """A burst of 120 subagents given the same long prompt, each marking two
    breakpoints, overflows what the proxy tracks under that prompt: it drops
    entries that may still live, so it can no longer tell what any transcript
    sharing the prompt has cached. This transcript then runs two commands
    and marks five minutes at message 5; the proxy tracks that entry. Its
    next request, a Read of a.py, comes 310 s later: the entry at 5 expired
    at 300 s, so the API read nothing, wrote the whole prompt again, and now
    holds only the entry at 7. The proxy, unsure of the transcript's cache,
    assumes the request read its previous one (end 5); that guess must not
    make the tracked entry, only maybe alive by then, count as surely read.
    Ten seconds on, an Edit of a.py makes the Read at message 6 dead: a cut
    at 6 reads nothing in the API and rewrites the whole 20k-token prompt,
    far more than the Read saves, so no epoch opens. Had the Read come 200 s
    after the entry at 5 was written, it would have read that entry for real
    and kept it alive five more minutes; the cut at 6 then reads the prompt
    from it and pays."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    first = {"role": "user", "content": [{"type": "text", "text": "task " + "ctx " * 20000}]}
    for k in range(120):
        sib = [first, _tu(f"s{k}", "Bash", {"command": f"job {k}"}), _tr(f"s{k}", f"out {k}")]
        rs.maybe_rescue(_marked(sib, -2, -1), None)
        clock.t += 0.5
    t = [first] + _bash_turn("b1", 10) + _bash_turn("b2", 10)
    t0 = clock.t
    rs.maybe_rescue(_marked(t, -1), None)  # writes the entry at 5
    assert rs.last_epoch is None
    t = t + _read_turn("r1", "/w/a.py", 27000)
    clock.t = t0 + pause
    rs.maybe_rescue(_marked(t, -1), None)  # reads the entry at 5 only if it still lives
    assert rs.last_epoch is None
    t = t + _edit_turn("e1", "/w/a.py")
    clock.t = t0 + pause + 10
    out, n = rs.maybe_rescue(_marked(t, -1), None)
    if opens:
        assert rs.last_epoch == "break_even" and n > 0
        assert "r1" in rs._elide_ids and "r1" in _stubbed(out)
    else:
        assert rs.last_epoch is None and n == 0 and _stubbed(out) == set()
        assert "r1" not in rs._elide_ids
        assert json.loads(out) == json.loads(_marked(t, -1))


@pytest.mark.parametrize("pause_ttl", ["1h", "5m"])
def test_a_forks_epoch_does_not_make_the_transcript_it_forked_from_cold(tmp_path, pause_ttl):
    """A transcript reads a big file and a small one, then pauses; its request
    before the pause is marked for an hour. A fork of it edits the big file,
    which opens an epoch that makes the big Read a stub in the fork. The
    transcript itself never edited that file, so it goes on sending the Read
    as it is. Ten minutes later its next request reads the hour-long entry,
    which keeps it another hour. Almost seven minutes after that it edits the
    small file: the API still holds that entry, and reads everything up to
    it, the big Read included, from the cache. The cache is warm and the
    small Read is not worth rewriting the conversation for. Had the request
    before the pause been marked for five minutes, nothing the transcript
    wrote would live by then: the cache is cold and the small Read goes for
    free."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    steps = [[{"role": "user", "content": "refactor the service"}],
             _read_turn("r1", "src/a.py", 80000), _read_turn("rx", "src/x.py", 4000),
             _bash_turn("b0", 300), _bash_turn("b1", 300)]
    t: list[dict] = []
    for step in steps:
        t = t + step
        clock.t += 5
        rs.maybe_rescue(_body(t), None)
    clock.t += 420
    t = t + _bash_turn("b2", 300)
    rs.maybe_rescue(_body(t, ttl=pause_ttl), None)  # the request before the pause

    clock.t += 5
    out, n = rs.maybe_rescue(_body(t + _edit_turn("fe", "src/a.py")), None)  # the fork
    assert rs.last_epoch == "break_even" and _stubbed(out) == {"r1"} and n == 1

    clock.t += 600
    t = t + _bash_turn("after", 300)
    out, n = rs.maybe_rescue(_body(t), None)
    assert rs.last_epoch is None and n == 0 and _stubbed(out) == set()  # the big Read, as it is

    clock.t += 400
    t = t + _edit_turn("te", "src/x.py")
    out, n = rs.maybe_rescue(_body(t), None)
    if pause_ttl == "1h":
        assert rs.last_epoch is None and n == 0 and "rx" not in rs._elide_ids and _stubbed(out) == set()
    else:
        assert rs.last_epoch == "cold" and "rx" in rs._elide_ids and _stubbed(out) == {"rx"}


@pytest.mark.parametrize("pause,cold", [(10.0, False), (3700.0, True)])
def test_a_transcript_whose_track_was_dropped_is_not_cold_after_an_uncached_request(
        tmp_path, monkeypatch, pause, cold):
    """The proxy has run for over an hour. A transcript with a long prompt
    has read a file and run a command, and its request marks its last
    message for five minutes. Then other conversations (subagents, side
    calls, each with its own first message) come by, enough that the proxy
    drops the transcript's track. The transcript edits the file in a request
    that marks no message, then sends a marked request ten seconds later.
    The API still holds the entry written eighteen seconds before, four
    positions back: the request reads everything up to it from the cache.
    Stubbing the Read would rewrite the long prompt's whole conversation, so
    no epoch opens. After a pause of over an hour instead, every entry the
    transcript wrote is gone: the cache is cold and the dead Read goes for
    free."""
    from ctx import rescue
    from ctx.rescue import RescueState

    monkeypatch.setattr(rescue, "_MAX_TRACKED_CONVERSATIONS", 2)
    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    clock.t += 3700
    t = [{"role": "user", "content": "refactor app.py " + "ctx " * 30000}]
    t = t + _read_turn("r1", "src/app.py", 27000) + _bash_turn("b1", 300)
    rs.maybe_rescue(_marked(t, -1), None)
    assert rs.last_epoch is None

    for i in range(3):  # other conversations: the transcript's track is dropped
        clock.t += 1
        rs.maybe_rescue(_marked([{"role": "user", "content": f"subagent prompt {i}"}], -1), None)

    clock.t += 5
    t = t + _edit_turn("e1", "src/app.py")
    out, n = rs.maybe_rescue(_marked(t), None)  # marks no message
    assert rs.last_epoch is None and n == 0 and _stubbed(out) == set()

    clock.t += pause
    t = t + _bash_turn("b2", 300)
    out, n = rs.maybe_rescue(_marked(t, -1), None)
    if cold:
        assert rs.last_epoch == "cold" and "r1" in rs._elide_ids and _stubbed(out) == {"r1"}
    else:
        assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids and _stubbed(out) == set()


@pytest.mark.parametrize("how", ["restart", "evicted"])
@pytest.mark.parametrize("pause,cold", [(460, False), (3700, True)])
def test_an_hour_long_entry_from_before_a_restart_keeps_the_transcript_warm(tmp_path, monkeypatch, how, pause, cold):
    """The client marks its last block for an hour, then the proxy restarts (or
    drops the conversation's track) and the client goes on marking for five
    minutes. Its first request after that reads the hour-long entry and writes
    a five-minute one. Nearly eight minutes on, an edit makes the deep Read
    dead: the five-minute entry has expired, but the hour-long one, read eight
    minutes ago and four messages back, still lives and the API reads it. The
    cache is warm and the Read is not worth rewriting the conversation for.
    Only once that entry too has had its hour is the cache cold and the Read
    free to go."""
    from ctx import rescue
    from ctx.rescue import RescueState

    if how == "evicted":
        monkeypatch.setattr(rescue, "_MAX_TRACKED_CONVERSATIONS", 2)
    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    t = [{"role": "user", "content": "refactor app.py\n" + "spec " * 30000}]
    t = t + _read_turn("r1", "src/app.py", 27000) + _bash_turn("b1")
    rs.maybe_rescue(_body(t, ttl="1h"), None)  # writes an entry at 5 that lives an hour
    assert rs.last_epoch is None
    clock.t += 30
    if how == "restart":
        rs.close()
        rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    else:
        for i in range(2):
            clock.t += 1
            rs.maybe_rescue(_body([{"role": "user", "content": f"other {i}"}]), None)
    clock.t += 10
    t = t + _bash_turn("b2")
    rs.maybe_rescue(_body(t), None)  # reads the entry at 5, writes one at 7 for five minutes
    assert rs.last_epoch is None
    clock.t += pause
    t = t + _edit_turn("e1", "src/app.py")
    out, n = rs.maybe_rescue(_body(t), None)
    if cold:
        assert rs.last_epoch == "cold" and "r1" in rs._elide_ids and _stubbed(out) == {"r1"}
    else:
        assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids
        assert json.loads(out) == json.loads(_body(t))


_IMG = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo" + "A" * 60000}}]


def _screenshot(image: bool) -> list[dict]:
    return [_tu("s1", "mcp__playwright__browser_take_screenshot", {}), _tr("s1", _IMG if image else "no screenshot")]


@pytest.mark.parametrize("image", [False, True])
def test_a_client_that_caches_nothing_stays_cold_when_a_screenshot_arrives(tmp_path, image):
    """The client marks no message, so the API caches none of the
    conversation and bills every request in full, stubs or not. Part way
    through, a screenshot arrives in a tool result: that changes what any
    message entry would be keyed on, but there is none to lose. When an Edit
    later leaves the early Read of the page dead, the Read goes at once, with
    or without the screenshot, however briefly the proxy has run."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    msgs = [{"role": "user", "content": "build the page"}]

    def send():
        clock.t += 5
        return rs.maybe_rescue(_body(msgs, ttl=None), 10.0)

    send()
    msgs += _read_turn("r1", "/w/page.html", 20000)
    send()
    for i in range(20):
        msgs += _bash_turn(f"b{i}", 300)
        send()
    msgs += _screenshot(image)
    send()
    for i in range(3):
        msgs += _bash_turn(f"c{i}", 300)
        send()
        assert rs.last_epoch is None
    msgs += _edit_turn("e1", "/w/page.html")
    out, n = send()
    assert rs.last_epoch == "cold" and n == 1 and _stubbed(out) == {"r1"}
    assert set(rs._elide_ids) == {"r1"}


def test_a_client_that_caches_nothing_stays_cold_after_its_screenshot_is_stubbed(tmp_path):
    """The client marks no message. Its screenshot is stubbed when the
    budget reaches the ceiling, so every later request sends the stub in the
    image's place; the API still holds nothing of the conversation. When an
    Edit later leaves a Read made after the stub dead, the Read goes at once:
    nothing is cached that its stub would make the API write again."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 20.0, break_even=True, clock=clock)
    msgs = [{"role": "user", "content": "build the page from this design spec\n" + "spec " * 20000}]

    def send(pct=10.0):
        clock.t += 5
        return rs.maybe_rescue(_body(msgs, ttl=None), pct)

    send()
    for i in range(10):
        msgs += _bash_turn(f"b{i}", 300)
        send()
    msgs += _screenshot(True)
    send()
    for i in range(7):
        msgs += _bash_turn(f"a{i}", 300)
        send()
    out, _ = send(40.0)  # at the ceiling: the screenshot goes
    assert rs.last_epoch is not None and "s1" in rs._elide_ids and "s1" in _stubbed(out)
    msgs += _read_turn("r9", "/w/page.html", 20000)
    send()
    for i in range(12):
        msgs += _bash_turn(f"q{i}", 300)
        send()
        assert rs.last_epoch is None
    msgs += _edit_turn("e9", "/w/page.html")
    out, n = send()
    assert rs.last_epoch == "cold" and n == 2 and _stubbed(out) == {"s1", "r9"}
    assert "r9" in rs._elide_ids


@pytest.mark.parametrize("ttl", ["5m", "1h"])
def test_a_client_that_caches_is_not_cold_when_the_same_screenshot_arrives(tmp_path, ttl):
    """The same session, but the client marks its last message on every
    request. The screenshot's arrival makes the entries written before it
    unreadable, yet each request since has written a new one, seconds ago,
    and those still live: the cache is not cold, so whatever the early Read's
    fate, it is never cut as if nothing were cached."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    msgs = [{"role": "user", "content": "build the page"}]

    def send():
        clock.t += 5
        return rs.maybe_rescue(_body(msgs, ttl=ttl), 10.0)

    send()
    msgs += _read_turn("r1", "/w/page.html", 20000)
    send()
    for i in range(20):
        msgs += _bash_turn(f"b{i}", 300)
        send()
    msgs += _screenshot(True)
    send()
    for i in range(3):
        msgs += _bash_turn(f"c{i}", 300)
        send()
    msgs += _edit_turn("e1", "/w/page.html")
    send()
    assert rs.last_epoch != "cold"


def _marked_inside(messages: list[dict], mark: bool = True) -> bytes:
    """A client that puts its breakpoint inside the last tool_result: on the
    request that marks it, it sends that result's text as one text block
    carrying the mark; every other result (this one too, on the next request)
    goes as the string it is. With ``mark`` False the request carries no
    breakpoint."""
    msgs = json.loads(json.dumps(messages))
    if mark:
        block = msgs[-1]["content"][-1]
        block["content"] = [{"type": "text", "text": block["content"], "cache_control": {"type": "ephemeral"}}]
    return json.dumps({"model": MODEL, "messages": msgs}).encode()


def _one_block_session(rs, clock, idle: float) -> list[tuple[str | None, set[str], bool]]:
    """A long spec and a Read of app.py, marked inside the Read's result; the
    Edit of app.py (the Read is dead) on a side request that caches nothing;
    ``idle`` seconds later, a command, marked inside its result. Returns, per
    request, the epoch, the ids sent as stubs, and whether the body went as
    it came."""
    clock.t += 3700  # the proxy has been up for over an hour
    msgs = [{"role": "user", "content": "port app.py to this spec\n" + "spec " * 20000}]
    msgs = msgs + _read_turn("r1", "/w/app.py", 27000)
    got = []

    def send(body: bytes) -> None:
        out, _ = rs.maybe_rescue(body, None)
        got.append((rs.last_epoch, _stubbed(out), out == body))

    send(_marked_inside(msgs))
    clock.t += 10
    msgs = msgs + _edit_turn("e1", "/w/app.py")
    send(_marked_inside(msgs, mark=False))
    clock.t += idle
    msgs = msgs + _bash_turn("b1")
    send(_marked_inside(msgs))
    return got


def test_a_result_marked_as_one_text_block_is_the_entry_its_string_reads(tmp_path):
    """The client marks inside a tool_result by sending its text as one text
    block that carries the breakpoint, and sends the same result as a string
    on the next request. The API reads the two the same, so the entry the
    Read's request wrote at the Read's result is the one later requests
    reach. Twenty seconds after it was written, the next marked request ends
    four messages on, well within reach, and the entry lives five minutes:
    the cache is warm, and the request reads the spec and the Read from it.
    Stubbing the dead Read now would write all of that again, so no epoch
    opens and the body goes as it came. Had seven minutes passed instead
    (the side request read nothing, so nothing kept the entry), the cache is
    cold, everything is written anyway, and the epoch stubs the dead Read."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path / "warm", 0.0, break_even=True, clock=clock)
    first, side, warm = _one_block_session(rs, clock, idle=10.0)
    assert first == (None, set(), True) and side == (None, set(), True)
    assert warm == (None, set(), True), "a warm transcript was taken as cold and rewritten"

    clock = _Clock()
    rs = RescueState(tmp_path / "idle", 0.0, break_even=True, clock=clock)
    first, side, cold = _one_block_session(rs, clock, idle=420.0)
    assert first == (None, set(), True) and side == (None, set(), True)
    assert cold == ("cold", {"r1"}, False)


def _last_two_users_nested(messages: list[dict], blocks: int) -> bytes:
    """A client whose tool_result content is a block list (``blocks`` text
    blocks) and that marks the last block of its last two user messages; in a
    tool_result the mark sits on the last block of its content."""
    msgs = json.loads(json.dumps(messages))
    for m in msgs:
        for b in m["content"] if isinstance(m["content"], list) else []:
            if b.get("type") == "tool_result" and isinstance(b.get("content"), str):
                text = b["content"]
                cut = len(text) // blocks
                parts = [text[:cut], text[cut:]] if blocks == 2 else [text]
                b["content"] = [{"type": "text", "text": p} for p in parts]
    for i in [i for i, m in enumerate(msgs) if m["role"] == "user"][-2:]:
        m = msgs[i]
        if isinstance(m["content"], str):
            m["content"] = [{"type": "text", "text": m["content"]}]
        blk = m["content"][-1]
        target = blk["content"][-1] if blk.get("type") == "tool_result" else blk
        target["cache_control"] = {"type": "ephemeral"}
    return json.dumps({"model": MODEL, "messages": msgs}).encode()


def _result(messages: list[dict], tid: str) -> dict:
    return next(
        b for m in messages if isinstance(m["content"], list) for b in m["content"]
        if b.get("type") == "tool_result" and b.get("tool_use_id") == tid
    )


def _unmarked(value):
    """``value`` without its breakpoints, which the cache does not match on."""
    if isinstance(value, dict):
        return {k: _unmarked(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_unmarked(v) for v in value]
    return value


@pytest.mark.parametrize("blocks", [1, 2])
def test_a_stub_stays_the_same_when_the_client_moves_a_breakpoint_nested_in_its_result(tmp_path, blocks):
    """The client marks its last two user messages, and in a tool_result the
    mark sits inside the content. When the edit kills the Read, the Read's
    result is the older of the two marked messages, so its breakpoint is
    nested in the very content the stub replaces. At the next request the
    client marks newer messages and the Read's result goes unmarked. The
    request that sent the stub left cache entries ending at the stubbed Read
    and at the Edit's result; the transcript only grew, and the cache does
    not match on where breakpoints sit, so every later request must send
    that prompt again byte for byte (breakpoints aside) to read them; else
    the cached prefix breaks at the Read and everything after it is written
    again."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    msgs: list[dict] = []
    for step in _shallow_read_steps():
        msgs = msgs + step
        clock.t += 5
        out, _ = rs.maybe_rescue(_last_two_users_nested(msgs, blocks), 10.0)
    sent = json.loads(_last_two_users_nested(msgs, blocks))["messages"]
    assert "cache_control" in json.dumps(sent[-3]["content"][0]["content"])  # the Read's result is marked
    assert rs.last_epoch == "break_even" and _stubbed(out) == {"r1"}
    first = _unmarked(json.loads(out)["messages"])
    for k in range(2):
        msgs = msgs + _bash_turn(f"later{k}")
        clock.t += 5
        body = _last_two_users_nested(msgs, blocks)
        assert "cache_control" not in json.dumps(_result(json.loads(body)["messages"], "r1"))  # the mark moved on
        later, _ = rs.maybe_rescue(body, 10.0)
        assert rs.last_epoch is None and _stubbed(later) == {"r1"}
        again = _unmarked(json.loads(later)["messages"])
        assert _result(again, "r1") == _result(first, "r1")  # the stub as first sent
        assert again[: len(first)] == first


_HOUR = {"type": "ephemeral", "ttl": "1h"}


def _pinned(messages: list[dict], pin: bool, null: bool = False) -> bytes:
    """As _body (a five-minute breakpoint on the last block), and, with ``pin``,
    an hour-long breakpoint on the text block inside the notes' Read result,
    kept there on every request, as an SDK marks a result's content. With
    ``null`` the result block itself says ``"cache_control": null``, as a
    client that serializes every field of its models sends."""
    doc = json.loads(_body(messages))
    if pin:
        for m in doc["messages"]:
            for b in m["content"] if isinstance(m["content"], list) else []:
                if b.get("type") == "tool_result" and b.get("tool_use_id") == "r1":
                    b["content"] = [{"type": "text", "text": b["content"], "cache_control": dict(_HOUR)}]
                    if null:
                        b["cache_control"] = None
    return json.dumps(doc).encode()


def _marks(value) -> list[dict]:
    """Every breakpoint in ``value``, at any depth."""
    if isinstance(value, dict):
        own = [value["cache_control"]] if isinstance(value.get("cache_control"), dict) else []
        return own + [cc for v in value.values() for cc in _marks(v)]
    if isinstance(value, list):
        return [cc for v in value for cc in _marks(v)]
    return []


def _pinned_session(rs, clock, pin: bool, null: bool = False):
    """A long spec, a Read of notes.md, an Edit of notes.md (the Read is dead
    and shallow), a Read of app.py, twelve commands, an Edit of app.py (that
    Read is dead, out of reach of the request's last breakpoint). Returns the
    epoch at the first Edit and every body sent from there on."""
    msgs = [{"role": "user", "content": "port app.py to this spec\n" + "spec " * 20000}]
    msgs = msgs + _read_turn("r1", "/w/notes.md", 9000)
    sent = []

    def send(m):
        clock.t += 5
        out, _ = rs.maybe_rescue(_pinned(m, pin, null), None)
        sent.append(out)

    send(msgs[:1])
    send(msgs)
    sent.clear()
    msgs = msgs + _edit_turn("e1", "/w/notes.md")
    send(msgs)
    first = (rs.last_epoch, _stubbed(sent[-1]))
    msgs = msgs + _read_turn("r2", "/w/app.py", 20000)
    send(msgs)
    for i in range(12):
        msgs = msgs + _bash_turn(f"b{i}", 300)
        send(msgs)
    msgs = msgs + _edit_turn("e2", "/w/app.py")
    send(msgs)
    return first, sent


@pytest.mark.parametrize("null", [False, True], ids=["plain", "null_mark"])
def test_a_breakpoint_nested_in_a_stubbed_result_is_still_sent_when_a_cut_counts_on_it(tmp_path, null):
    """The client keeps an hour-long breakpoint inside the content of its Read
    of notes.md, and a five-minute one at the end of each request. The Edit of
    notes.md kills that Read and it goes as a stub at once; the stub replaces
    the content the breakpoint sat in, so the breakpoint moves onto the
    result. Every later request then still caches the conversation at the
    Read's end for an hour, and when the Edit of app.py kills a Read 26
    positions back, out of reach of the request's last breakpoint, a cut there
    reads that entry and pays: the epoch opens. Had the stub left the
    breakpoint behind, no request would have written that entry, and the same
    cut would rewrite the whole conversation, spec and all. The same client
    without the hour-long breakpoint keeps the deep Read: the pinned client's
    epoch rests on that entry alone. A result block that says it has no
    breakpoint of its own (``"cache_control": null``) still takes the one
    nested in it."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path / "plain", 0.0, break_even=True, clock=clock)
    first, sent = _pinned_session(rs, clock, pin=False, null=null)
    assert first == ("break_even", {"r1"})
    assert rs.last_epoch is None and _stubbed(sent[-1]) == {"r1"}  # the deep Read stays

    clock = _Clock()
    rs = RescueState(tmp_path / "pinned", 0.0, break_even=True, clock=clock)
    first, sent = _pinned_session(rs, clock, pin=True, null=null)
    assert first == ("break_even", {"r1"})
    assert rs.last_epoch == "break_even" and _stubbed(sent[-1]) == {"r1", "r2"}
    # The cut counted on the entry at the notes' Read; every request since the
    # stub went must have carried the breakpoint that writes and keeps it.
    for k, out in enumerate(sent):
        r1 = json.loads(out)["messages"][2]
        assert _stubbed(json.dumps({"messages": [r1]}).encode()) == {"r1"}
        assert _HOUR in _marks(r1), f"request {k} after the stub sends no breakpoint at the notes' Read"


def _said_bash_turn(tid: str) -> list[dict]:
    """A command the assistant announces first: its message takes two
    positions, the text and the call."""
    turn = _bash_turn(tid)
    turn[0]["content"].insert(0, {"type": "text", "text": f"Running {tid}."})
    return turn


@pytest.mark.parametrize("how", ["restart", "evicted"])
@pytest.mark.parametrize(
    "commands,said,cold", [(2, False, False), (8, False, False), (8, True, True), (12, False, True)]
)
def test_entries_the_proxy_never_saw_keep_a_transcript_warm_only_within_reach(
        tmp_path, monkeypatch, how, commands, said, cold):
    """The client marks its last block for an hour, then the proxy restarts
    (or drops the conversation's track) and the client goes on with some
    commands, marking each request's last block for five minutes. Seven
    minutes on, an edit makes the deep Read dead. The five-minute entries
    have expired; the hour-long one, which the proxy never saw, may live.
    Two or eight commands on it lies within 20 positions and the API reads
    it: the cache is warm, and the Read is not worth rewriting the
    conversation for. Twelve commands on, or eight that the assistant each
    announces in a text block (three positions a command), it lies over 20
    positions back, out of the request's reach, and nothing the request can
    read lives: the cache is cold and the Read goes for free."""
    from ctx import rescue
    from ctx.rescue import RescueState

    if how == "evicted":
        monkeypatch.setattr(rescue, "_MAX_TRACKED_CONVERSATIONS", 2)
    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    t = [{"role": "user", "content": "refactor app.py\n" + "spec " * 30000}]
    t = t + _read_turn("r1", "src/app.py", 27000) + _bash_turn("b0")
    rs.maybe_rescue(_body(t, ttl="1h"), None)  # an entry at 5 that lives an hour
    assert rs.last_epoch is None
    clock.t += 30
    if how == "restart":
        rs.close()
        rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    else:
        for i in range(2):
            clock.t += 1
            rs.maybe_rescue(_body([{"role": "user", "content": f"other {i}"}]), None)
    for i in range(commands):
        clock.t += 5
        t = t + (_said_bash_turn if said else _bash_turn)(f"b{i + 1}")
        rs.maybe_rescue(_body(t), None)
        assert rs.last_epoch is None
    clock.t += 420
    t = t + _edit_turn("e1", "src/app.py")
    out, n = rs.maybe_rescue(_body(t), None)
    if cold:
        assert rs.last_epoch == "cold" and "r1" in rs._elide_ids and _stubbed(out) == {"r1"}
    else:
        assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids and _stubbed(out) == set()


@pytest.mark.parametrize("pause,cold", [(420.0, False), (3700.0, True)])
def test_a_span_the_proxy_never_saw_still_counts_once_others_crowd_it_out(tmp_path, pause, cold):
    """The proxy restarts while the client's last request cached the
    conversation for an hour. The client's next request is the first the
    proxy sees of it; then more forks of the same prompt come by than the
    proxy keeps unseen spans of, each first seen part way through. Seven
    minutes on, an edit makes the deep Read dead: the hour-long entry from
    before the restart, a few positions back, still lives and the API reads
    it, so the Read is not worth rewriting the conversation for. Dropping
    its span to make room must not forget that. (What the forks may have
    cached is only the shared prompt, too far back to read.) After an hour
    and more it is gone, and the cache is cold."""
    from ctx import rescue
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    head = [{"role": "user", "content": "refactor app.py\n" + "spec " * 30000}]
    t = head + _read_turn("r1", "src/app.py", 27000)
    for i in range(12):  # past the reach of the prompt the forks share
        t = t + _bash_turn(f"b{i}")
    rs.maybe_rescue(_body(t), None)  # the first request the proxy sees
    assert rs.last_epoch is None
    for i in range(rescue._MAX_HIDDEN_SPANS):
        clock.t += 1
        rs.maybe_rescue(_body(head + _read_turn(f"f{i}", f"src/f{i}.py", 300) + _bash_turn(f"g{i}")), None)
        assert rs.last_epoch is None
    clock.t += pause
    t = t + _edit_turn("e1", "src/app.py")
    out, n = rs.maybe_rescue(_body(t), None)
    if cold:
        assert rs.last_epoch == "cold" and "r1" in rs._elide_ids and _stubbed(out) == {"r1"}
    else:
        assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids and _stubbed(out) == set()


def _resumed(tmp_path, clock, commands: int = 1):
    """A long spec, a Read of app.py and a command: the client's last request
    caches it for an hour, then the proxy restarts. The client goes on with
    ``commands`` commands, each request marked for five minutes; the first is
    the first request the proxy sees."""
    from ctx.rescue import RescueState

    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    t = [{"role": "user", "content": "refactor app.py\n" + "spec " * 30000}]
    t = t + _read_turn("r1", "src/app.py", 27000) + _bash_turn("b0")
    for i in range(commands):
        clock.t += 5
        t = t + _bash_turn(f"b{i + 1}")
        rs.maybe_rescue(_body(t), None)
        assert rs.last_epoch is None
    return rs, t


@pytest.mark.parametrize("pause,cold", [(3650.0, False), (3670.0, True)])
def test_entries_the_proxy_never_saw_may_live_an_hour_and_a_minute_after_a_read(tmp_path, pause, cold):
    """As above, two commands on: the hour-long entry the proxy never saw lies
    within reach of every request since the restart, and the proxy cannot
    tell which of them read it last. So it may live an hour after the last
    of them, and within a minute of that its fate is uncertain: the cache is
    not taken for cold. Past that it is."""
    clock = _Clock()
    rs, t = _resumed(tmp_path, clock, commands=2)
    clock.t += pause
    t = t + _edit_turn("e1", "src/app.py")
    out, n = rs.maybe_rescue(_body(t), None)
    if cold:
        assert rs.last_epoch == "cold" and "r1" in rs._elide_ids and _stubbed(out) == {"r1"}
    else:
        assert rs.last_epoch is None and n == 0 and _stubbed(out) == set()


def test_requests_that_reach_what_the_proxy_never_saw_keep_it_alive(tmp_path):
    """The client's last request before the restart caches the conversation
    for an hour. After it the client sends the same conversation again every
    four minutes for over an hour (a session left polling), marking five
    minutes: each request reads the hour-long entry and keeps it alive for
    another hour. Seven minutes after the last one, an edit makes the deep
    Read dead: the entry still lives, two messages back, so the cache is warm
    and the Read is not worth rewriting the conversation for."""
    clock = _Clock()
    rs, t = _resumed(tmp_path, clock)
    for _ in range(17):
        clock.t += 240
        rs.maybe_rescue(_body(t), None)
        assert rs.last_epoch is None
    clock.t += 420
    t = t + _edit_turn("e1", "src/app.py")
    out, n = rs.maybe_rescue(_body(t), None)
    assert rs.last_epoch is None and n == 0 and "r1" not in rs._elide_ids and _stubbed(out) == set()


def test_what_another_transcript_may_hold_unseen_does_not_keep_this_one_warm(tmp_path):
    """After the restart the proxy first sees one transcript part way through:
    it may hold hour-long entries the proxy never saw. A second transcript of
    the same prompt, which the proxy sees from its first message, shares only
    that prompt with it. Seven minutes after its last request, an edit deep
    into it (over 20 positions past the prompt) makes its Read dead. Its own
    entries have expired, and of the first transcript's it could read only
    the prompt's, out of reach: the cache is cold."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    head = [{"role": "user", "content": "refactor\n" + "spec " * 30000}]
    a = head + _read_turn("r1", "src/a.py", 27000)
    for i in range(12):
        a = a + _bash_turn(f"a{i}")
    rs.maybe_rescue(_body(a), None)  # first seen part way through
    b = head + [{"role": "assistant", "content": [{"type": "text", "text": "Which file first?"}]},
                {"role": "user", "content": "b.py"}]
    b = b + _read_turn("q1", "src/b.py", 27000)
    for i in range(12):
        b = b + _bash_turn(f"c{i}")
    for j in range(1, len(b) + 1, 2):  # seen from its first message
        clock.t += 5
        rs.maybe_rescue(_body(b[:j]), None)
        assert rs.last_epoch is None
    clock.t += 420
    b = b + _edit_turn("e1", "src/b.py")
    out, _ = rs.maybe_rescue(_body(b), None)
    assert rs.last_epoch == "cold" and "q1" in rs._elide_ids and _stubbed(out) == {"q1"}


def test_an_hour_long_phase_long_past_does_not_keep_later_entries_warm(tmp_path):
    """The client caches for an hour, goes quiet for longer than that, then
    comes back caching for five minutes. Seven minutes after its last
    request, an edit makes the deep Read dead: every entry has expired, the
    hour-long ones long ago, so the cache is cold."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    t = [{"role": "user", "content": "refactor app.py\n" + "spec " * 30000}]
    t = t + _read_turn("r1", "src/app.py", 27000) + _bash_turn("b0")
    for j in range(1, len(t) + 1, 2):
        clock.t += 5
        rs.maybe_rescue(_body(t[:j], ttl="1h"), None)
        assert rs.last_epoch is None
    clock.t += 3700
    for i in range(2):
        clock.t += 5
        t = t + _bash_turn(f"b{i + 1}")
        rs.maybe_rescue(_body(t), None)
        assert rs.last_epoch is None
    clock.t += 420
    t = t + _edit_turn("e1", "src/app.py")
    out, _ = rs.maybe_rescue(_body(t), None)
    assert rs.last_epoch == "cold" and "r1" in rs._elide_ids and _stubbed(out) == {"r1"}


def test_break_even_cut_defers_only_a_cut_that_kills_the_entry_the_request_reads():
    """A request whose last breakpoint (7) lies before the entry it would
    read near its end (8) writes nothing past that breakpoint: a cut that
    kills that entry leaves its rebuild to the next request, whose
    breakpoints are not known yet, so it is not taken. The same cut is priced
    for a request with a breakpoint at its end, and a cut past the entry
    keeps it and is priced as usual."""
    from ctx.rescue import break_even_cut

    pos = list(range(11))
    kw = {"ratio": 25.0, "horizon": 10.0}
    tokens = [100] * 10
    tokens[5] = 30000
    assert break_even_cut(tokens, pos, [6, 8], {5: 29000}, anchors=[7], **kw) is None
    assert break_even_cut(tokens, pos, [6, 8], {5: 29000}, anchors=[7, 10], **kw)[1] == 5
    tokens = [100] * 10
    tokens[8] = 30000
    assert break_even_cut(tokens, pos, [6, 8], {8: 29000}, anchors=[7], **kw)[1] == 8


def test_a_stub_reads_the_same_whether_its_result_came_as_a_string_or_one_text_block(tmp_path):
    """Once the Read is stubbed, the client sends its result as a string in
    one request and, marking it, as one text block in the next (as an SDK
    wraps content to put a breakpoint on it). The cache reads both the same,
    so the stub must not change: a changed stub would rebuild everything
    after it."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    t = [{"role": "user", "content": "fix a.py"}] + _read_turn("r1", "/w/a.py", 27000)
    for i in range(3):
        t = t + _bash_turn(f"b{i}")
    for j in range(1, len(t) + 1, 2):
        clock.t += 5
        rs.maybe_rescue(_body(t[:j]), None)
    t = t + _edit_turn("e1", "/w/a.py")
    clock.t += 5
    first, _ = rs.maybe_rescue(_body(t), None)
    assert rs.last_epoch == "break_even" and _stubbed(first) == {"r1"}

    def r1(out: bytes) -> dict:
        block = json.loads(out)["messages"][2]["content"][0]
        return {k: v for k, v in block.items() if k != "cache_control"}

    t = t + _bash_turn("b9")
    wrapped = json.loads(json.dumps(t))
    result = wrapped[2]["content"][0]
    result["content"] = [{"type": "text", "text": result["content"], "cache_control": {"type": "ephemeral"}}]
    clock.t += 5
    again, _ = rs.maybe_rescue(_body(wrapped), None)
    assert _stubbed(again) == {"r1"} and r1(again) == r1(first)


def _plan_step_session(turns: int = 40) -> list[dict]:
    """A long session whose large early Read a late Edit supersedes."""
    m: list[dict] = [{"role": "user", "content": "port the app"}]
    m += _read_turn("r1", "/w/f.py", 30000)
    for i in range(turns):
        m += _bash_turn(f"b{i}", 8000)
    return m + _edit_turn("e1", "/w/f.py")


@pytest.mark.parametrize("young", [False, True])
@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("quiet", [False, True])
def test_a_cold_epoch_under_another_model_waits_for_the_transcripts_warm_cache(tmp_path, quiet, image, young):
    """A plan step (or ``/model`` and back) sends the transcript under a
    second model, whose own cache is cold. Frozen ids are stubbed under every
    model, so stubbing the early dead Read would make the first model's next
    request rebuild everything after it: while that model may still read its
    entries, no cut before them opens; once it cannot, the cold epoch does.
    An image early in the transcript changes nothing: both models' requests
    carry it (a shorter session, whose entries the first model all keeps).
    Nor does the proxy's age: it relayed the transcript from its first
    message, so the second model holds no entry it never saw."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    if not young:
        clock.t += 3700  # up longer than any entry lives
    m = _plan_step_session()
    if image:
        m = _plan_step_session(turns=10)
        m = m[:1] + _image_turn("s0") + m[1:]
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n]), 10.0)
        assert rs.last_epoch is None  # the deep cut does not pay under the warm model
    clock.t += 400 if quiet else 10
    out, _ = rs.maybe_rescue(_body(m, model="claude-opus-5-5"), 10.0)
    if quiet:
        assert rs.last_epoch == "cold" and _stubbed(out) == {"r1"}
    else:
        assert rs.last_epoch is None and not _stubbed(out)
        clock.t += 10
        out, _ = rs.maybe_rescue(_body(m), 10.0)
        assert rs.last_epoch is None and not _stubbed(out)


def test_a_cut_past_what_another_model_may_read_still_opens(tmp_path):
    """The other model's entry bounds the cut, not the epoch: a dead block
    after the newest entry it may read is still free to elide."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += 3700
    m = _plan_step_session(turns=4)
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n], ttl="1h"), 10.0)
    m = m + _read_turn("r2", "/w/g.py", 30000) + _edit_turn("e2", "/w/g.py")
    clock.t += 400  # the first model's entry at len(m) - 4 may still live (1h)
    rs.maybe_rescue(_body(m, model="claude-opus-5-5"), 10.0)
    assert "r2" in rs._elide_ids and "r1" not in rs._elide_ids


@pytest.mark.parametrize("keep, cut", [(0, 3), (3, 3), (4, None)])
def test_break_even_cut_takes_no_cut_that_kills_what_another_model_may_read(keep, cut):
    """``keep``: the newest entry another model's request may still read. A
    cut before it would kill it; a cut at it leaves it whole."""
    from ctx.rescue import break_even_cut

    tokens = [100] * 12
    tokens[3] = 30000
    got = break_even_cut(tokens, list(range(13)), [], {3: 29000}, ratio=25.0, horizon=10, keep=keep)
    assert (got[1] if got else None) == cut


def _fork_session() -> list[dict]:
    return [
        {"role": "user", "content": "port app.py to this spec\n" + "spec " * 20000},
        *_read_turn("r1", "/w/f.py", 40500),
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "p1"},
        *_read_turn("g1", "/w/g.py", 10800),
        *_edit_turn("e1", "/w/f.py"),
        *_edit_turn("e2", "/w/g.py"),
    ]


def _last_two(messages: list[dict], users: bool = False) -> bytes:
    """A client that marks its last two messages (or last two user messages)."""
    msgs = json.loads(json.dumps(messages))
    for m in [m for m in msgs if m["role"] == "user"][-2:] if users else msgs[-2:]:
        if isinstance(m["content"], str):
            m["content"] = [{"type": "text", "text": m["content"]}]
        m["content"][-1]["cache_control"] = {"type": "ephemeral"}
    return json.dumps({"model": MODEL, "messages": msgs}).encode()


@pytest.mark.parametrize("users", [False, True])
@pytest.mark.parametrize("fork", [False, True])
def test_a_fork_that_sends_a_frozen_block_as_it_is_shares_no_entry_with_its_stub(tmp_path, fork, users):
    """Two live branches of one conversation. After A's cold epoch stubs the
    Read its Edit superseded, a fork from before that Edit sends the Read as
    it is: the entry it writes is not one A's requests can read. Counting it
    as A's would price a cut that rewrites A's whole prefix as cheap."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    a = _fork_session()

    def send(msgs: list[dict]) -> set[str]:
        out, _ = rs.maybe_rescue(_last_two(msgs, users), None)
        return _stubbed(out)

    for n in (1, 3, 5, 7):
        send(a[:n])
        clock.t += 5
    clock.t += 400
    assert send(a[:9]) == {"r1"} and rs.last_epoch == "cold"
    clock.t += 5
    if fork:
        assert not send(a[:4] + [{"role": "user", "content": "p1, but in rust"}])
        clock.t += 5
    assert send(a[:11]) == {"r1"} and rs.last_epoch is None


def test_the_tracker_tells_a_stub_from_its_block_and_one_note_from_another(tmp_path):
    """The cache holds what the proxy sends. A frozen block goes as a stub
    under the note of the entry that holds in its transcript, or as it is when
    none holds or its stub would not be smaller: only the same bytes share an
    entry."""
    from ctx.rescue import RescueState, _prefix_chain

    rs = RescueState(tmp_path, 0.0, break_even=True)
    rs._freeze({"r1": "superseded by e1"}, {}, {("r", "r1"): "e1"})
    rs._freeze({"r1": "superseded by e9"}, {}, {("r", "r1"): "e9"})
    head = _fork_session()[:3]
    a, b, c = (head + _edit_turn(e, "/w/f.py") for e in ("e1", "e9", "e8"))

    def chain(m: list[dict]) -> list[int]:
        return _req_view(m, rs=rs).chain

    assert chain(a)[:3] == chain(b)[:3] == chain(c)[:3] == _prefix_chain(a)[:3]
    assert len({chain(a)[3], chain(b)[3], chain(c)[3]}) == 3
    assert chain(c) == _prefix_chain(c)  # sent as it is: the client's own bytes
    tiny = [{"role": "user", "content": "go"}, *_bash_turn("t1", 10)]
    rs._freeze({"t1": None}, {}, {})
    assert chain(tiny) == _prefix_chain(tiny)  # its stub would not be smaller
    big = {"file_path": "/w/f.py", "old_string": "x" * 5000, "new_string": "y"}
    edit = [{"role": "user", "content": "go"}, _tu("u1", "Edit", big), _tr("u1", "Edited /w/f.py")]
    assert chain(edit) == _prefix_chain(edit)
    rs._freeze({}, {"u1": None}, {})
    assert chain(edit)[:2] == _prefix_chain(edit)[:2] and chain(edit)[2] != _prefix_chain(edit)[2]


_OPUS = "claude-opus-5-5"


def _with_marks(messages: list[dict], *, model: str = MODEL, at: tuple[int, ...] = (), last: str | None = "5m") -> bytes:
    """A request with a breakpoint of lifetime ``last`` on its last block (none
    for None), and an hour-long one on each message index in ``at``."""
    doc = json.loads(_body(messages, ttl=last, model=model))
    for i in at:
        m = doc["messages"][i]
        if isinstance(m["content"], str):
            m["content"] = [{"type": "text", "text": m["content"]}]
        m["content"][-1]["cache_control"] = dict(_HOUR)
    return json.dumps(doc).encode()


def _sibling(tag: str, turns: int) -> list[dict]:
    """A transcript with the same first message as _plan_step_session, and
    nothing else in common."""
    m: list[dict] = [{"role": "user", "content": "port the app"}]
    for i in range(turns):
        m += _bash_turn(f"{tag}{i}", 8000)
    return m


@pytest.mark.parametrize(
    "case, opens",
    [
        ("same", False),  # its entry at the end of what it sent is within reach
        ("uncached", False),  # within reach of the request's end, which stands for its next one's
        ("sibling", True),  # it holds another transcript's entries, not this one's
        ("far", True),  # its entry lies out of reach of the request's end
        ("far, marked", False),  # ... but within reach of the request's own breakpoint
        ("expired 330", False),  # may still live: 300 s plus the 60 s margin
        ("expired 400", True),
    ],
)
def test_another_models_entry_bounds_the_cut_only_where_its_next_request_may_read_it(tmp_path, case, opens):
    """While the main model is warm (here kept so by a sibling transcript
    where needed), a plan step under a second model takes the deep dead Read
    only if no entry the main model may still read lies past it."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += 3700  # up longer than any entry lives: the plan model's own cache is known cold
    m = _plan_step_session(turns=12)
    n = len(m)
    before = m[:5] if case.startswith("far") else _sibling("z", 13) if case == "sibling" else m[: n - 2]
    rs.maybe_rescue(_with_marks(before), 10.0)
    assert rs.last_epoch is None
    age = int(case.split()[1]) if case.startswith("expired") else 10
    if case.startswith("expired"):
        clock.t += age - 10
        rs.maybe_rescue(_with_marks(_sibling("z", 13)), 10.0)  # the main model is not quiet
        clock.t += 10
    else:
        clock.t += age
    body = _with_marks(m, model=_OPUS, at=(4,) if case == "far, marked" else (), last=None if case == "uncached" else "5m")
    out, _ = rs.maybe_rescue(body, 10.0)
    if opens:
        assert rs.last_epoch == "cold" and _stubbed(out) == {"r1"}
    else:
        assert rs.last_epoch is None and not _stubbed(out)


@pytest.mark.parametrize(
    ("first", "turns", "epoch"),
    [("port the app", 20, None), ("port the app", 1, "cold"), ("another task", 20, "cold")],
)
def test_another_models_doubt_bounds_the_cut_only_in_its_own_conversation(tmp_path, first, turns, epoch):
    """The main model's track dropped an entry that may still live (more
    sibling transcripts than it keeps entries for), so any transcript of its
    conversation may have its previous request cached: a plan step takes no
    cut before it, unless that lies past every request the main model sent
    (the entry it dropped ends at or before one of them). A conversation with
    another first message says nothing about this one."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += 3700
    for i in range(34):
        clock.t += 1
        m = [{"role": "user", "content": first}]
        for j in range(turns):
            m += _bash_turn(f"s{i}_{j}", 300)
        rs.maybe_rescue(_with_marks(m), 10.0)
    (main,) = rs._convs.values()
    assert main.dropped and not main.vouched(clock.t)
    assert main.top == 1 + 2 * turns
    clock.t += 10
    plan = _plan_step_session(turns=12)
    assert len(plan) < main.top or turns == 1  # past the plan step's end: bound at its previous request
    out, _ = rs.maybe_rescue(_with_marks(plan, model=_OPUS), 10.0)
    assert rs.last_epoch == epoch
    assert _stubbed(out) == (set() if epoch is None else {"r1"})


@pytest.mark.parametrize("last", ["5m", None])
@pytest.mark.parametrize("resumed", [True, False])
def test_what_another_model_may_hold_unseen_bounds_the_cut(tmp_path, resumed, last):
    """A session resumed under a proxy younger than an hour may hold
    hour-long entries the proxy never saw, under the main model, until an
    hour after it was first seen, even once that model's tracked entries have
    expired. A plan step an hour later, when the proxy knows its own model's
    cache is cold, takes no cut before them, whether or not it caches a
    message."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    m = _plan_step_session(turns=12)
    if resumed:
        clock.t += 10
        rs.maybe_rescue(_with_marks(m[:-2]), 10.0)
        assert rs.last_epoch is None
    clock.t = 1000 + 3665  # the proxy is past an hour; that span is not
    out, _ = rs.maybe_rescue(_with_marks(m, model=_OPUS, last=last), 10.0)
    if resumed:
        assert rs.last_epoch is None and not _stubbed(out)
    else:
        assert rs.last_epoch == "cold" and _stubbed(out) == {"r1"}


@pytest.mark.parametrize("young", [True, False])
def test_a_plan_step_mid_session_leaves_a_pause_cold(tmp_path, young):
    """A plan step sends two requests under another model; the main model
    then takes over again, and an Edit makes the early Read dead, too deep to
    pay for while the cache is warm. After a pause longer than any entry
    lives the cache is cold, and the Read goes: the proxy relayed the
    transcript from its first message, so the requests the plan step sent
    were seen, and leave the main model no span of entries it never saw.
    So in the proxy's first hour, which is every `ctx wrap` session's, as
    later."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    if not young:
        clock.t += 3700
    m = [{"role": "user", "content": "port the app"}] + _read_turn("r1", "/w/f.py", 30000)
    for i in range(30):
        m += _bash_turn(f"b{i}", 8000)
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n]), 10.0)
    for i in range(2):
        m += _bash_turn(f"p{i}", 300)
        clock.t += 10
        rs.maybe_rescue(_body(m, model=_OPUS), 10.0)
    m += _edit_turn("e1", "/w/f.py")
    clock.t += 10
    out, _ = rs.maybe_rescue(_body(m), 10.0)
    assert rs.last_epoch is None and not _stubbed(out)  # too deep while warm
    assert not any(t.hidden for t in rs._convs.values())
    clock.t += 400  # a permission prompt left open: every entry has expired
    m += _bash_turn("z", 300)
    out, _ = rs.maybe_rescue(_body(m), 10.0)
    assert rs.last_epoch == "cold" and _stubbed(out) == {"r1"}


@pytest.mark.parametrize("young", [True, False])
def test_reads_a_plan_mode_model_made_go_cold_after_the_main_models_edits(tmp_path, young):
    """``opusplan``: the plan model reads the files from the first message on,
    the main model edits each. While the plan model may still read its
    entries, no cut before them opens; after a pause, every dead Read goes
    in one cold epoch, in a young proxy as in an old one."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    if not young:
        clock.t += 3700
    m = [{"role": "user", "content": "port the app"}]
    clock.t += 10
    rs.maybe_rescue(_body(m, model=_OPUS), 10.0)
    for i in range(4):
        m += _read_turn(f"r{i}", f"/w/f{i}.py", 30000)
        clock.t += 10
        rs.maybe_rescue(_body(m, model=_OPUS), 10.0)
    for i in range(4):
        m += _edit_turn(f"e{i}", f"/w/f{i}.py")
        clock.t += 10
        out, _ = rs.maybe_rescue(_body(m), 10.0)
        assert rs.last_epoch is None and not _stubbed(out)  # the plan model may read them
    clock.t += 400
    m += _bash_turn("z", 300)
    out, _ = rs.maybe_rescue(_body(m), 10.0)
    assert rs.last_epoch == "cold" and _stubbed(out) == {"r0", "r1", "r2", "r3"}


@pytest.mark.parametrize("plan_first", [False, True])
def test_a_resumed_sessions_unseen_entries_still_bound_another_models_request(tmp_path, plan_first):
    """A session resumed under a young proxy may hold entries from before it
    started, under any model, up to where the proxy first saw it. A request
    under the other model right after, which the proxy saw come straight on
    from one it relayed, notes no span of its own; the first one's span still
    keeps its cache from counting as cold after a pause, and its cut from
    going below where the proxy first saw the transcript."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    first, then = (_OPUS, MODEL) if plan_first else (MODEL, _OPUS)
    m = _plan_step_session(turns=12)[:-2]
    clock.t += 10
    rs.maybe_rescue(_body(m, model=first), 10.0)
    assert rs.last_epoch is None
    m += _edit_turn("e1", "/w/f.py")
    clock.t += 400  # every entry the proxy saw has expired; one it never saw may not have
    out, _ = rs.maybe_rescue(_body(m, model=then), 10.0)
    assert rs.last_epoch is None and not _stubbed(out)
    m += _read_turn("r2", "/w/g.py", 30000) + _edit_turn("e2", "/w/g.py")
    clock.t += 10
    rs.maybe_rescue(_body(m, model=then), 10.0)
    assert "r2" in rs._elide_ids and "r1" not in rs._elide_ids  # a cut past it still goes


@pytest.mark.parametrize("settled", [True, False])
def test_a_dropped_track_notes_its_span_though_another_model_saw_the_request(tmp_path, settled):
    """The main model's track, holding hour-long entries, is pushed out of the
    64 tracked conversations while a plan step goes on under another model.
    When the main model comes back, the plan model saw its previous request,
    but what the dropped track knew is gone: it notes the span of entries it
    never saw all the same, so after a pause that outlives the plan step's
    five-minute entries, but not the main model's, the cache is not cold."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    if settled:
        clock.t += _SETTLED
    m = [{"role": "user", "content": "port the app"}] + _read_turn("r1", "/w/f.py", 30000)
    for i in range(30):
        m += _bash_turn(f"b{i}", 8000)
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n], ttl="1h"), 10.0)
    main = RescueState._conversation_key({"model": MODEL}, m)
    m += _bash_turn("p0", 300)
    clock.t += 10
    rs.maybe_rescue(_body(m, model=_OPUS), 10.0)
    # pairs of helpers share their first messages, so none is dropped before
    # the oldest track, the main model's
    _side_requests(rs, clock, 31, models=("claude-haiku-5-5", MODEL), tag="pairs")
    clock.t += 0.5
    rs.maybe_rescue(_body([{"role": "user", "content": "helper pairs0"}], model="claude-fable-5-2"), 1.0)
    assert main not in rs._convs and main in rs._evicted
    m += _bash_turn("p1", 300)
    clock.t += 10
    rs.maybe_rescue(_body(m, model=_OPUS), 10.0)
    m += _edit_turn("e1", "/w/f.py")
    clock.t += 400
    out, _ = rs.maybe_rescue(_body(m, ttl="1h"), 10.0)
    assert rs.last_epoch is None and not _stubbed(out)
    assert [h.end for h in rs._convs[main].hidden] == [len(m)]


def test_a_request_another_key_saw_leaves_no_span_and_one_after_it_is_not_fresh():
    """``note`` with ``peers`` (the requests the transcript's other keys saw):
    the previous request relayed under another model leaves no span; a span
    noted where none of the last requests was seen under any key, but an
    earlier one past the first message was, is not ``fresh`` (the proxy saw
    the transcript before it, so it holds nothing from before the proxy
    started); with no such request, it is."""
    from ctx.rescue import _ConvTrack

    m = [{"role": "user", "content": "port the app"}]
    for i in range(6):
        m += _bash_turn(f"b{i}", 300)
    view = _req_view(m)
    n = len(m)
    track = _ConvTrack()
    track.note(view, 0.0, peers=({(n - 2, view.chain[n - 2]): True},))
    assert track.hidden == []
    track.note(view, 0.0, peers=({(5, view.chain[5]): True},))
    assert [(h.end, h.fresh) for h in track.hidden] == [(n, False)]
    track = _ConvTrack()
    track.note(view, 0.0, peers=({(1, view.chain[1]): True},))
    assert [(h.end, h.fresh) for h in track.hidden] == [(n, True)]


def test_a_key_whose_last_request_another_key_saw_takes_that_keys_live_shared_spans():
    """``note`` with ``peer_spans``: where only another key saw the previous
    request, the key takes a copy of each of that key's spans that may still
    live and that the request shares a prefix with, as it was (its end, its
    last read, whether it may hold entries from before the proxy started),
    once however often it is offered; a read under this key refreshes its copy,
    not the other key's span, whose entries are under another model."""
    from ctx.rescue import LONGEST_CACHE_TTL_S, _ConvTrack, _Hidden

    m = [{"role": "user", "content": "port the app"}]
    for i in range(6):
        m += _bash_turn(f"b{i}", 300)
    view = _req_view(m)
    other = _req_view([{"role": "user", "content": "port the other app"}] + _bash_turn("z", 300) * 3)
    n = len(m)
    seen = ({(n - 2, view.chain[n - 2]): True},)
    live = _Hidden(5, list(view.chain[:6]), 100.0, True)
    dead = _Hidden(7, list(view.chain[:8]), 100.0 - LONGEST_CACHE_TTL_S - 120, True)
    apart = _Hidden(5, list(other.chain[:6]), 100.0, True)
    assert apart.shared(view) == 0
    spans = [live, dead, apart]
    track = _ConvTrack()
    track.note(view, 150.0, peers=seen, peer_spans=(spans,))
    track.note(view, 160.0, peers=seen, peer_spans=(spans,))
    assert [(h.end, h.last, h.fresh) for h in track.hidden] == [(5, 100.0, True)]
    assert track.hidden[0] is not live and track.top == 5 and not track.dropped
    track.hidden[0].last = 170.0
    assert live.last == 100.0


@pytest.mark.parametrize("variant", ["resumed", "restarted", "five_minute"])
def test_a_plan_step_first_through_a_young_proxy_leaves_the_main_models_old_entries_kept(tmp_path, variant):
    """A session resumed under the main model (or relayed by the proxy's
    previous instance: ``restarted``) wrote hour-long entries before the proxy
    started. The first request the proxy sees is a plan step under another
    model, after an Edit that makes the early Read dead; the main model's next
    request comes straight on from it, so notes no span of its own, but it may
    read the old entries all the same, and keeps them alive for an hour. The
    plan model's span stands for them: the main model's track takes it and
    refreshes it as its own requests may read it. An hour after the plan step,
    a rewind under the main model (or its next turns, ``five_minute``, whose
    five-minute breakpoints still read the hour-long entries) opens no epoch
    whose cut would kill them."""
    from ctx.rescue import RescueState

    clock = _Clock()
    m = [{"role": "user", "content": "Fix the parser. " + "context " * 12000}]
    m += _read_turn("r1", "/w/p.py", 8100) + _bash_turn("b1", 10) + _bash_turn("b2", 10) + _bash_turn("b3", 10)
    if variant == "restarted":
        first = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
        for n in range(1, len(m) + 1, 2):
            clock.t += 20
            first.maybe_rescue(_body(m[:n], ttl="1h"), None)
        assert first.last_epoch is None
        first.close()
    t0 = clock.t
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    ttl = "5m" if variant == "five_minute" else "1h"
    m += _edit_turn("e1", "/w/p.py")
    m += [{"role": "assistant", "content": "Tests pass."}, {"role": "user", "content": "plan the next step"}]
    clock.t = t0 + 5
    rs.maybe_rescue(_body(m, model=_OPUS, ttl=ttl), None)
    m += [{"role": "assistant", "content": "Plan: refactor."}, {"role": "user", "content": "go ahead"}]
    clock.t = t0 + 200
    out, _ = rs.maybe_rescue(_body(m, ttl=ttl), None)
    assert rs.last_epoch is None and not _stubbed(out)
    main = RescueState._conversation_key({"model": MODEL}, m)
    assert [h.end for h in rs._convs[main].hidden] == [13]
    if variant == "five_minute":
        for k, t in enumerate((1400, 2600, 3700)):
            m += _bash_turn(f"x{k}", 10)
            clock.t = t0 + t
            out, _ = rs.maybe_rescue(_body(m, ttl=ttl), None)
            assert rs.last_epoch is None and not _stubbed(out)
    else:
        clock.t = t0 + 3700
        out, _ = rs.maybe_rescue(_body(m[:14] + [{"role": "user", "content": "first add a test"}], ttl=ttl), None)
        assert rs.last_epoch is None and not _stubbed(out)
    rs.close()


def _handoff(rs, clock, *, plan: bool = True) -> list[dict]:
    """The main model reads a large file and runs twenty commands; a plan step
    goes out under a second model (unless not ``plan``), and the main model
    takes over again. Returns the transcript with the next turn's Edit, which
    makes the Read dead, not yet sent. Alone, the main model's epoch on it
    pays: the Read outweighs rebuilding the twenty commands."""
    m: list[dict] = [{"role": "user", "content": "port the app"}] + _read_turn("r1", "/w/f.py", 120_000)
    for i in range(20):
        m += _bash_turn(f"b{i}", 4000)
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n]), 10.0)
    m += [{"role": "assistant", "content": "plan?"}, {"role": "user", "content": "plan the port"}]
    clock.t += 10
    rs.maybe_rescue(_body(m, model=_OPUS if plan else MODEL), 10.0)
    m += [{"role": "assistant", "content": "plan: edit f.py"}, {"role": "user", "content": "go"}]
    clock.t += 20
    rs.maybe_rescue(_body(m), 10.0)
    assert rs.last_epoch is None
    return m + _edit_turn("e1", "/w/f.py")


def _side_requests(
    rs, clock, k: int, gap: float = 0.5, models: tuple[str, ...] = ("claude-haiku-5-5",), tag: str = ""
) -> None:
    """``k`` other conversations (subagents, helper calls), each with its own
    first message, sent under each of ``models`` in turn."""
    for j in range(k):
        for model in models:
            clock.t += gap
            rs.maybe_rescue(_body([{"role": "user", "content": f"helper {tag}{j}"}], model=model), 1.0)


@pytest.mark.parametrize(
    "between, plan, epoch",
    [
        ("nothing", True, None),
        ("63 others", True, None),  # they make room first: the plan model's track is kept
        ("31 pairs, 1 other", True, None),  # when every track shares its transcript, it is dropped
        ("restart", True, None),  # ... or lost with the proxy
        ("64 others", False, "break_even"),  # the main model's own dropped track is priced
        ("restart", False, None),  # the proxy cannot tell which model wrote what it never saw
        ("restart, 3600 s on", False, None),  # ... for as long as an entry may live
        ("restart, the prompt again", False, None),  # ... though a new session shares its first message
        ("restart, 3700 s on", False, "cold"),  # then a conversation it sees part way is known cold
        ("nothing", False, "break_even"),
    ],
)
def test_a_dropped_track_of_another_model_still_bounds_the_cut(tmp_path, between, plan, epoch):
    """The Read is worth stubbing for the main model alone, but the plan
    model's entry after it may still live, and that model's next request would
    rebuild from the cut. The bound holds after the proxy drops the plan
    model's track: pushed out of the 64 tracked conversations by side
    requests, or lost with a restart, before which it was written. The main
    model's own track, once dropped, prices what it never saw as its own."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = _handoff(rs, clock, plan=plan)
    dropped = RescueState._conversation_key({"model": _OPUS if plan else MODEL}, m)
    if between.endswith(("others", "other")):
        for part in between.split(", "):
            k, what = part.split()
            pair = ("claude-haiku-5-5", MODEL) if what == "pairs" else ("claude-haiku-5-5",)
            _side_requests(rs, clock, int(k), models=pair, tag=what)
        assert (dropped in rs._convs) == (between == "63 others" and plan)
    elif between.startswith("restart"):
        rs.close()
        rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
        if between.endswith(" on"):
            clock.t += float(between.split()[1])
        if between.endswith("again"):
            rs.maybe_rescue(_body(m[:1]), 10.0)
    clock.t += 10
    out, _ = rs.maybe_rescue(_body(m), 10.0)
    assert rs.last_epoch == epoch
    assert _stubbed(out) == ({"r1"} if epoch else set())


@pytest.mark.parametrize(
    "others, since, cold",
    [(62, 140, False), (63, 140, False), (64, 140, False), (64, 3655, False), (64, 3665, True)],
)
def test_a_plan_step_is_not_cold_while_the_main_models_dropped_track_may_be_warm(tmp_path, others, since, cold):
    """Side requests push the main model's track out of the 64 tracked
    conversations (with 63, the plan step's own track does) while its
    hour-long cache of the transcript is warm. A plan step under a second
    model, whose own cache is cold, takes no cut before it; once none of the
    main model's entries may live (an hour, plus the 60 s margin, after its
    last request), the cold epoch opens."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = _plan_step_session()
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n], ttl="1h"), 10.0)
        assert rs.last_epoch is None
    last = clock.t
    _side_requests(rs, clock, others, gap=2.0)
    clock.t = last + since
    out, _ = rs.maybe_rescue(_body(m, model=_OPUS), 10.0)
    if cold:
        assert rs.last_epoch == "cold" and _stubbed(out) == {"r1"}
    else:
        assert rs.last_epoch is None and not _stubbed(out)


def test_dropped_tracks_past_the_limit_put_every_transcript_in_doubt(tmp_path, monkeypatch):
    """Past _MAX_LOST_TRACKS the oldest dropped track is forgotten, and until
    its entries could no longer live any transcript may hold them: a plan step
    takes no cut before the transcript's previous request."""
    import ctx.rescue as R

    monkeypatch.setattr(R, "_MAX_LOST_TRACKS", 2)
    clock = _Clock()
    rs = R.RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = _plan_step_session()
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n], ttl="1h"), 10.0)
    _side_requests(rs, clock, 63, gap=2.0)  # the main model's track: dropped
    clock.t += 10
    for j in range(3):  # three more: the main model's is forgotten
        rs.maybe_rescue(_body([{"role": "user", "content": f"busy {j}"}] + _bash_turn(f"x{j}"), ttl="1h"), 1.0)
        _side_requests(rs, clock, 1)
    key = R.RescueState._conversation_key({"model": MODEL}, m)
    assert key not in rs._lost and rs._lost_all >= clock.t
    out, _ = rs.maybe_rescue(_body(m, model=_OPUS), 10.0)
    assert rs.last_epoch is None and not _stubbed(out)


def _thinking(messages: list[dict], change: str | None) -> bytes:
    """A request under the usual fingerprint (thinking with a 4000-token
    budget), or with ``change``: a one-turn bigger budget, or a forced tool."""
    doc = json.loads(_body(messages)) | {"thinking": {"type": "enabled", "budget_tokens": 4000}}
    if change == "thinking":
        doc["thinking"] = {"type": "enabled", "budget_tokens": 31999}
    elif change == "tool_choice":
        doc.pop("thinking")
        doc["tool_choice"] = {"type": "tool", "name": "Bash"}
    return json.dumps(doc).encode()


@pytest.mark.parametrize("change", ["thinking", "tool_choice"])
@pytest.mark.parametrize("stays", [False, True])
def test_a_one_turn_fingerprint_change_takes_no_cut_before_the_usual_ones_entries(tmp_path, change, stays):
    """One request goes out with another thinking budget (a one-turn
    ``ultrathink``) or a forced tool. It reads none of the entries written
    under the usual fingerprint, but the next request, back on it, does, and
    frozen ids are stubbed whatever the fingerprint: so it takes no cut before
    them. A fingerprint the transcript keeps takes the cut once they can no
    longer live."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = [{"role": "user", "content": "fix the bug in app.py"}] + _read_turn("r1", "/w/app.py", 24_000)
    for i in range(12):
        m += _bash_turn(f"b{i}", 8000)
    m += _edit_turn("e1", "/w/app.py")
    for k in range(3):
        m += _bash_turn(f"c{k}", 3000)
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_thinking(m[:n], None), None)
        assert rs.last_epoch is None  # the deep Read does not pay under the warm fingerprint
    m += [{"role": "assistant", "content": "done"}, {"role": "user", "content": "why?"}]
    clock.t += 10
    out, _ = rs.maybe_rescue(_thinking(m, change), None)
    assert rs.last_epoch is None and not _stubbed(out)
    if stays:
        m += [{"role": "assistant", "content": "because"}, {"role": "user", "content": "go on"}]
        clock.t += 400  # the usual fingerprint's entries have died
        out, _ = rs.maybe_rescue(_thinking(m, change), None)
        assert rs.last_epoch is not None and _stubbed(out) == {"r1"}


def test_a_side_questions_entries_outlast_the_main_sessions_own_in_the_tracker(tmp_path):
    """Claude Code marks the last two messages, an hour long, with thinking
    on; a side question (``/btw``) sends the transcript and one more message
    with ``tool_choice`` none, another fingerprint. The main requests never
    refresh its entries, so once the tracker holds more than it keeps they
    were the least recently used and went first, though they live: then
    nothing bounded the cut, and the dead Read's stub killed the entry the
    next side question reads. Each request's own fingerprint's entries go
    first."""
    from ctx.rescue import _MAX_TRACKED_ENDS, RescueState

    hour = {"type": "ephemeral", "ttl": "1h"}

    def main(m: list[dict]) -> bytes:
        marks = (-2, -1) if len(m) > 1 else (-1,)
        return json.dumps(json.loads(_marked(m, *marks, ttl=hour)) | {"tools": _TOOLS}).encode()

    def side(m: list[dict], q: str) -> bytes:
        doc = json.loads(main(m + [{"role": "user", "content": q}]))
        return json.dumps(doc | {"tool_choice": {"type": "none"}}).encode()

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    m: list[dict] = [{"role": "user", "content": "implement the LRU cache"}]
    steps = [_bash_turn(f"x{j}", 1500) for j in range(8)] + [_read_turn("r1", "/w/cache.py", 40_000)]
    steps += [None, _edit_turn("e1", "/w/cache.py")] + [_bash_turn(f"t{j}", 1500) for j in range(6)] + [None]
    steps += [_bash_turn(f"z{j}", 1500) for j in range(4)]
    clock.t += 5
    rs.maybe_rescue(main(m), None)
    for step in steps:
        clock.t += 5
        out, _ = rs.maybe_rescue(side(m, "btw, is it O(1)?") if step is None else main(m := m + step), None)
        assert rs.last_epoch is None and not _stubbed(out)
    track = next(iter(rs._convs.values()))
    assert len(track.entries) == _MAX_TRACKED_ENDS and track.dropped
    prefixes = [pre for _e, _c, pre in track.entries]
    # The first side question's entry on the transcript outlived the main
    # requests (its other, off the transcript, went at the second's record).
    assert sorted(e for e, _c, pre in track.entries if prefixes.count(pre) < 16) == [19, 33, 34]
    rs.close()


def test_frozen_blocks_are_sized_once_however_many_there_are(tmp_path, monkeypatch):
    """Every request sizes each frozen block it sends to know its stub: once
    the frozen blocks outnumber the candidates' memo, an LRU scanned in a
    cycle would size every one again on every request (difflib for an edit)."""
    import ctx.rescue as R

    monkeypatch.setattr(R, "_MAX_SAVINGS_MEMO", 4)
    clock = _Clock()
    rs = R.RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    m: list[dict] = [{"role": "user", "content": "go"}]
    for i in range(6):
        m += _read_turn(f"r{i}", f"/w/f{i}.py") + _edit_turn(f"e{i}", f"/w/f{i}.py")
    rs._freeze({f"r{i}": f"superseded_edit:/w/f{i}.py" for i in range(6)}, {},
               {("r", f"r{i}"): f"e{i}" for i in range(6)})
    sized: list[str] = []
    real = R._elision_saving

    def counting(kind, block, *a, **k):
        sized.append(kind)
        return real(kind, block, *a, **k)

    monkeypatch.setattr(R, "_elision_saving", counting)
    clock.t += 5
    first, _ = rs.maybe_rescue(_body(m), 10.0)
    assert _stubbed(first) == {f"r{i}" for i in range(6)}
    sized.clear()
    clock.t += 5
    again, _ = rs.maybe_rescue(_body(m + _bash_turn("z")), 10.0)
    assert _stubbed(again) == _stubbed(first) and sized == []


def test_another_models_span_bounds_the_cut_whatever_began_it(tmp_path, monkeypatch):
    """Requests of the main model the proxy never saw (another client sent
    them) leave a span on its track, though the proxy saw the transcript
    begin. Once the proxy has dropped too many tracks to tell which it never
    saw, a plan step under a second model takes no cut before that span."""
    import ctx.rescue as R

    monkeypatch.setattr(R, "_MAX_EVICTED_KEYS", 0)
    clock = _Clock()
    rs = R.RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    _side_requests(rs, clock, 65)
    assert rs._evicted is True
    m: list[dict] = [{"role": "user", "content": "port the app"}] + _read_turn("r1", "/w/f.py", 120_000)
    for i in range(20):
        m += _bash_turn(f"b{i}", 4000)
    for n in (1, 3, 5):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n]), 10.0)
    clock.t += 10
    rs.maybe_rescue(_body(m, ttl=None), 10.0)  # the requests between came by another way
    (main,) = [t for k, t in rs._convs.items() if t.hidden and k == R.RescueState._conversation_key({"model": MODEL}, m)]
    assert not main.hidden[-1].fresh
    clock.t += 10
    out, _ = rs.maybe_rescue(_body(m + _edit_turn("e1", "/w/f.py"), model=_OPUS), 10.0)
    assert rs.last_epoch is None and not _stubbed(out)


def test_a_track_dropped_twice_keeps_the_longer_of_its_lifetimes(tmp_path):
    """The main model's track, holding hour-long entries, is dropped; the
    same conversation key comes back with a new five-minute transcript and is
    dropped again. The first transcript's entries still live after the second
    one's have died, so a plan step on it ten minutes on takes no cut."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = _plan_step_session()
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n], ttl="1h"), 10.0)
    main = RescueState._conversation_key({"model": MODEL}, m)
    _side_requests(rs, clock, 64)
    assert main not in rs._convs and main in rs._lost
    clock.t += 10
    rs.maybe_rescue(_body(m[:1]), 10.0)  # the same prompt again, cached for five minutes
    _side_requests(rs, clock, 64)
    assert main not in rs._convs
    clock.t += 600
    out, _ = rs.maybe_rescue(_body(m, model=_OPUS), 10.0)
    assert rs.last_epoch is None and not _stubbed(out)


def test_dropped_tracks_that_died_make_room_before_any_is_forgotten(tmp_path, monkeypatch):
    """Past _MAX_LOST_TRACKS, dropped tracks none of whose entries may live go
    first: forgetting one that may (and so putting every transcript in doubt)
    is the last resort. Here the dead one makes room, and the main model's
    own epoch opens as it would with nothing dropped."""
    import ctx.rescue as R

    monkeypatch.setattr(R, "_MAX_TRACKED_CONVERSATIONS", 2)
    monkeypatch.setattr(R, "_MAX_LOST_TRACKS", 2)
    clock = _Clock()
    rs = R.RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED

    def other(tag: str, ttl: str) -> None:
        clock.t += 10
        rs.maybe_rescue(_body([{"role": "user", "content": f"task {tag}"}] + _bash_turn(tag), ttl=ttl), 1.0)

    m: list[dict] = [{"role": "user", "content": "port the app"}] + _read_turn("r1", "/w/f.py", 120_000)
    for i in range(20):
        m += _bash_turn(f"b{i}", 4000)
    other("a", "1h")
    other("b", "5m")
    other("c", "1h")  # drops a
    clock.t += 10
    rs.maybe_rescue(_body(m[:1]), 10.0)  # drops b, while it may live
    clock.t += 400  # b's entries have died
    other("e", "1h")  # drops c: three dropped, one too many
    assert rs._lost_all < clock.t and len(rs._lost) == 2
    for n in range(3, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n]), 10.0)
    m += [{"role": "assistant", "content": "plan?"}, {"role": "user", "content": "go"}]
    m += _edit_turn("e1", "/w/f.py")
    clock.t += 10
    out, _ = rs.maybe_rescue(_body(m), 10.0)
    assert rs.last_epoch == "break_even" and _stubbed(out) == {"r1"}


def test_what_a_dropped_track_never_saw_keeps_it_remembered_for_an_hour(tmp_path):
    """The main model's track is dropped, comes back part way through (what
    the proxy did not see in between may be cached for an hour) and is dropped
    again. Ten minutes on, its five-minute entries have died but those it
    never saw may not have: a plan step takes no cut before them."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = _plan_step_session()
    for n in range(1, len(m) - 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n]), 10.0)
    _side_requests(rs, clock, 64)
    clock.t += 10
    rs.maybe_rescue(_body(m[:-2]), 10.0)
    main = rs._convs[RescueState._conversation_key({"model": MODEL}, m)]
    assert main.hidden and main.last + main.life < main.hidden[-1].last + 3600
    _side_requests(rs, clock, 64)
    clock.t += 600
    out, _ = rs.maybe_rescue(_body(m, model=_OPUS), 10.0)
    assert rs.last_epoch is None and not _stubbed(out)


def test_a_frozen_blocks_stub_is_decided_again_for_another_note_or_size(tmp_path):
    """Whether a frozen block goes as a stub depends on its note (a branch
    that froze it again under a later entry sends that one) and on its size
    (the stub must be smaller): neither reuses the other's decision."""
    import ctx.rescue as R

    rs = R.RescueState(tmp_path, 70.0, break_even=True)
    prefix, private = R._stub_prefix(rs.state_dir), R._is_private_state_dir(rs.state_dir)
    short, long_ = "superseded_edit:/w/a.py", "superseded_edit:/w/" + "deep/" * 60 + "a.py"

    def block(k: int) -> dict:
        return _tr("r1", "x" * k)["content"][0]

    k = next(k for k in range(100, 20_000, 25)
             if R._elision_saving("r", block(k), short, prefix, private) is not None)
    assert R._elision_saving("r", block(k), long_, prefix, private) is None
    with R._LOCK:
        assert rs._stubs("r", "r1", block(k), short, prefix, private)
        assert not rs._stubs("r", "r1", block(k), long_, prefix, private)
        assert rs._stubs("r", "r1", block(20_000), short, prefix, private)
        assert not rs._stubs("r", "r1", block(50), short, prefix, private)


def _image_turn(tid: str) -> list[dict]:
    """A browser tool call whose result is an image."""
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBOR" + "A" * 50_000}}
    return [
        _tu(tid, "mcp__playwright__browser_take_screenshot", {}),
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": [image]}]},
    ]


@pytest.mark.parametrize(
    "between, epoch",
    [("an image", "break_even"), ("a plan step, then an image", "break_even"), ("nothing", None)],
)
def test_an_images_arrival_frees_the_cut_from_entries_under_the_old_count(tmp_path, between, epoch):
    """Adding an image anywhere invalidates every message entry, so the
    request that brings one reads nothing and an epoch there is free. The
    entries written before it, the main model's or a plan step's, sit under
    the old image count: no request that continues the transcript reads them
    again, so they do not stop the cut. Without the image the dead Read is
    too deep to pay for while the cache is warm."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = [{"role": "user", "content": "fix the layout"}] + _read_turn("r1", "/w/page.tsx", 40_000)
    for i in range(10):
        m += _bash_turn(f"b{i}", 20_000)
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n]), 10.0)
    m += _edit_turn("e1", "/w/page.tsx")
    clock.t += 10
    rs.maybe_rescue(_body(m), 10.0)
    assert rs.last_epoch is None  # warm: the deep cut does not pay
    if "plan step" in between:
        m += [{"role": "assistant", "content": "plan?"}, {"role": "user", "content": "plan the fix"}]
        clock.t += 10
        rs.maybe_rescue(_body(m, model=_OPUS), 10.0)
        assert rs.last_epoch is None
    m += _image_turn("s1") if "image" in between else _bash_turn("s1")
    clock.t += 10
    out, _ = rs.maybe_rescue(_body(m), 10.0)
    assert rs.last_epoch == epoch
    assert _stubbed(out) == ({"r1"} if epoch else set())


def test_helper_calls_make_room_before_a_transcripts_tracks(tmp_path):
    """Past 64 tracked conversations, the proxy drops helper calls and
    subagents (no other track shares their first message) before either
    model's track of a transcript sent under two, whose entries bound each
    other's cut: neither is dropped however many come."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = _handoff(rs, clock)
    keys = {RescueState._conversation_key({"model": model}, m) for model in (MODEL, _OPUS)}
    _side_requests(rs, clock, 200)
    assert keys <= set(rs._convs) and len(rs._convs) == 64
    assert not keys & set(rs._lost)


def test_a_track_nothing_of_which_may_live_makes_room_first_and_leaves_no_doubt(tmp_path, monkeypatch):
    """A conversation none of whose entries may live any more is dropped
    before a warm one, though the warm one is the less recently used, and
    leaves nothing to remember: when it comes back part way, its track is not
    taken for one that dropped entries it never saw again."""
    import ctx.rescue as R

    monkeypatch.setattr(R, "_MAX_TRACKED_CONVERSATIONS", 2)
    clock = _Clock()
    rs = R.RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    warm = [{"role": "user", "content": "warm task"}] + _bash_turn("w1")
    done = [{"role": "user", "content": "done task"}] + _bash_turn("d1")
    rs.maybe_rescue(_body(warm, ttl="1h"), 10.0)
    clock.t += 10
    rs.maybe_rescue(_body(done), 10.0)  # five minutes
    clock.t += 400  # its entries have died; the hour-long ones have not
    rs.maybe_rescue(_body([{"role": "user", "content": "new task"}]), 10.0)
    k_warm, k_done = (R.RescueState._conversation_key({"model": MODEL}, x) for x in (warm, done))
    assert k_warm in rs._convs and k_done not in rs._convs
    assert k_done not in rs._lost and k_done not in rs._evicted
    clock.t += 10
    rs.maybe_rescue(_body(done + _bash_turn("d2") + _bash_turn("d3")), 10.0)
    assert not rs._convs[k_done].hidden


def test_a_dropped_track_that_reached_past_the_request_bounds_it_at_its_previous_request(tmp_path):
    """The main model's track, whose hour-long entries reach past where the
    user rewound to (and past a later, shorter request), is dropped. A
    request under a second model on the rewound branch takes no cut before
    that branch's previous request, which the main model cached."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = _plan_step_session(turns=12)
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n], ttl="1h"), 10.0)
    clock.t += 10
    rs.maybe_rescue(_body(m[:5], ttl="1h"), 10.0)  # rewound further back, for a moment
    main = RescueState._conversation_key({"model": MODEL}, m)
    _side_requests(rs, clock, 64)
    assert main in rs._lost and rs._lost[main][2] == len(m)
    branch = m[:-6] + _edit_turn("e2", "/w/f.py")
    clock.t += 10
    out, _ = rs.maybe_rescue(_body(branch, model=_OPUS), 10.0)
    assert rs.last_epoch is None and not _stubbed(out)


def test_the_newest_end_any_dropped_track_of_the_transcript_reached_bounds_the_cut(tmp_path):
    """Two of the transcript's other tracks are dropped: the plan model's,
    which reached the plan step, and one that only reached its fifth
    message. The plan model's bounds the cut."""
    from ctx.rescue import RescueState, _ConvTrack

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = _handoff(rs, clock)
    _side_requests(rs, clock, 31, models=("claude-haiku-5-5", MODEL), tag="pairs")
    _side_requests(rs, clock, 1, tag="other")
    opus = RescueState._conversation_key({"model": _OPUS}, m)
    assert opus in rs._lost
    rs._lose("early", _ConvTrack(first=rs._lost[opus][0], last=clock.t, life=300.0, top=5), clock.t)
    clock.t += 10
    out, _ = rs.maybe_rescue(_body(m), 10.0)
    assert rs.last_epoch is None and not _stubbed(out)


def test_a_span_counts_toward_the_newest_end_its_key_reached(tmp_path):
    """A span noted before the request is priced (which may fail) already
    counts toward the newest end the key reached: a dropped track's bound
    covers it."""
    from ctx.rescue import _ConvTrack

    m = _plan_step_session(turns=3)
    track = _ConvTrack(first="port the app")
    track.note(_req_view(m), 1000.0)
    assert track.hidden and track.top == len(m)


def test_a_dropped_tracks_bound_reaches_no_further_than_its_requests(tmp_path):
    """When every tracked conversation shares its transcript with another
    model's, the plan model's track is dropped after all. Its entries all end
    at or before the plan step, so a Read made dead long after, out of reach
    of it, is stubbed as if nothing had been dropped."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = _handoff(rs, clock)[:-2]  # without the Edit of the early Read
    opus = RescueState._conversation_key({"model": _OPUS}, m)
    _side_requests(rs, clock, 31, models=("claude-haiku-5-5", MODEL), tag="pairs")
    _side_requests(rs, clock, 1, tag="other")
    assert opus not in rs._convs and opus in rs._lost
    for i in range(12):
        m += _bash_turn(f"c{i}", 4000)
        clock.t += 10
        rs.maybe_rescue(_body(m), 10.0)
    m += _read_turn("r2", "/w/g.py", 60_000)
    clock.t += 10
    rs.maybe_rescue(_body(m), 10.0)
    m += _edit_turn("e2", "/w/g.py")
    clock.t += 10
    out, _ = rs.maybe_rescue(_body(m), 10.0)
    assert opus in rs._lost  # still remembered: its entries may live
    assert rs.last_epoch == "break_even" and _stubbed(out) == {"r2"}


def _early_hour_mark_session(turns: int = 35) -> list[dict]:
    """A large Read, an hour-long breakpoint on the message after it, then
    ``turns`` short commands."""
    m: list[dict] = [{"role": "user", "content": "port the app"}] + _read_turn("r1", "/w/f.py", 120_000)
    m += [{"role": "assistant", "content": "read it"}, {"role": "user", "content": "go on"}]
    for i in range(turns):
        m += _bash_turn(f"b{i}", 300)
    return m


def _parallel_turn(tag: str, calls: int = 12) -> list[dict]:
    """One turn of ``calls`` parallel commands, each result followed by a
    note: two lookback positions apiece."""
    uses = [{"type": "tool_use", "id": f"{tag}{i}", "name": "Bash", "input": {"command": "ls"}}
            for i in range(calls)]
    results: list[dict] = []
    for i in range(calls):
        results += [{"type": "tool_result", "tool_use_id": f"{tag}{i}", "content": "ok"},
                    {"type": "text", "text": f"note {i}"}]
    return [{"role": "assistant", "content": uses}, {"role": "user", "content": results}]


@pytest.mark.parametrize("how", ["dropped", "in doubt", "too many dropped"])
def test_a_dropped_or_doubtful_tracks_bound_holds_at_the_requests_early_breakpoints(tmp_path, how):
    """The other model's conversation reached message 31 and was dropped (or
    is in doubt, or one of too many dropped): an entry it held may end
    anywhere up to there, or up to the previous request, such as at the
    hour-long breakpoint on message 5. The request's breakpoints are there
    and at its end, after a turn of 12 parallel commands with a note on each
    result, out of reach of 31 and of its previous request: the newest end it may read is 5, so no cut
    goes before it."""
    from ctx.rescue import RescueState, _ConvTrack, _cumpos

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = _early_hour_mark_session() + _parallel_turn("p")
    body = _with_marks(m, at=(4,))
    view = _req_view(m, body=body)
    first = rs._first_key(m)
    track = _ConvTrack(first=first)
    other = _ConvTrack(first=first, last=clock.t, life=3600.0, top=31)
    if how == "dropped":
        rs._lose("opus", other, clock.t)
    elif how == "in doubt":
        other.dropped = True
        rs._convs["opus"] = other
    else:
        rs._lost_all = clock.t + 3600.0
    assert rs._kept("main", track, view, clock.t, lambda: _cumpos(m)) == 5



def test_the_previous_request_is_the_newest_the_proxy_saw_of_a_retry_a_side_question_and_a_turn(tmp_path):
    """``_previous_end``: the newest end, of the request's own (a retry), one
    a message before it (a side question appended to the transcript) and the
    turn before, at which a track of the transcript, under any key that shares
    its first message, saw a request of it; with none seen, one a message
    before the request's own, which bounds both a turn and a side question."""
    from ctx.rescue import RescueState, _ConvTrack

    rs = RescueState(tmp_path, 70.0, break_even=True, clock=_Clock())
    m = [{"role": "user", "content": "port the app"}]
    for i in range(4):
        m += _bash_turn(f"b{i}", 300)
    view = _req_view(m)
    n = len(m)
    first = rs._first_key(m)
    track, other, apart = _ConvTrack(first=first), _ConvTrack(first=first), _ConvTrack(first="another")
    rs._convs.update(main=track, opus=other, helper=apart)
    assert rs._previous_end(track, view) == n - 1
    apart.seen[(n, view.chain[n])] = True
    assert rs._previous_end(track, view) == n - 1
    track.seen[(n - 2, view.chain[n - 2])] = True
    assert rs._previous_end(track, view) == n - 2
    other.seen[(n - 1, view.chain[n - 1])] = True
    assert rs._previous_end(track, view) == n - 1
    track.seen[(n, view.chain[n])] = True
    assert rs._previous_end(track, view) == n
    track.seen.clear()
    other.seen.clear()
    other.seen[(n - 3, view.chain[n - 3])] = True
    assert rs._previous_end(track, view) == n - 1


@pytest.mark.parametrize("how", ["in doubt", "dropped", "too many dropped"])
def test_a_side_question_bounds_the_cut_at_a_doubtful_tracks_request_before_it(tmp_path, how):
    """Another model's track, in doubt, saw the transcript's request a message
    before this one: a side question (the transcript and one more user
    message). An entry it dropped may end there, the end the side question's
    breakpoint reaches, so no cut goes before it. Where the proxy dropped
    that track (or too many to remember), what it saw is gone: the guess is
    a message before the request, which bounds a side question too."""
    from ctx.rescue import RescueState, _ConvTrack, _cumpos

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = [{"role": "user", "content": "port the app"}]
    for i in range(6):
        m += _bash_turn(f"b{i}", 300)
    side = m + [{"role": "user", "content": "side question"}]
    view = _req_view(side)
    n = len(side)
    first = rs._first_key(m)
    track = _ConvTrack(first=first)
    other = _ConvTrack(first=first, last=clock.t, life=3600.0, top=n - 1)
    if how == "in doubt":
        other.dropped = True
        other.seen[(n - 1, view.chain[n - 1])] = True
        rs._convs["opus"] = other
    elif how == "dropped":
        rs._lose("opus", other, clock.t)
    else:
        rs._lost_all = clock.t + 3600.0
    assert rs._kept("main", track, view, clock.t, lambda: _cumpos(side)) == n - 1


@pytest.mark.parametrize("shape", ["retry", "side question"])
def test_a_request_in_doubt_reads_the_previous_request_the_proxy_saw(tmp_path, shape):
    """Subagents that share the transcript's model and first message push its
    entries out of the 32 the key keeps while they may live: the key is in
    doubt, and the transcript is taken to have its previous request cached.
    The request is sent again (a retry), or with a side question appended: the
    previous request the proxy saw ends at its own end, or a message before
    it, where the entry it reads holds the large result the transcript ends
    with. Past --rescue-pct an old large result is a candidate, but its cut
    would rewrite that result too, so it does not pay and no epoch opens."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = [{"role": "user", "content": "port the app"}] + _bash_turn("big", 120_000)
    for i in range(10):
        m += _bash_turn(f"b{i}", 300)
    m += _bash_turn("last", 400_000)
    for n in range(1, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_body(m[:n]), 10.0)
    for i in range(34):
        clock.t += 0.5
        rs.maybe_rescue(_body(_sibling(f"s{i}", 1)), 10.0)
    track = rs._convs[RescueState._conversation_key({"model": MODEL}, m)]
    assert track.dropped and not track.vouched(clock.t)
    request = m if shape == "retry" else m + [{"role": "user", "content": "side question"}]
    clock.t += 5
    out, _ = rs.maybe_rescue(_body(request), 75.0)
    assert rs.last_epoch is None and not _stubbed(out)

def test_a_plan_steps_hour_long_entry_outlives_its_tracks_drop(tmp_path):
    """The plan model sent the transcript with the main model's hour-long
    breakpoint on message 5; its track is dropped. Far past the plan step,
    the main model's Edit makes the Read before 5 dead: it is not stubbed,
    since the plan model's entry at 5 may live (and would serve its next
    plan step)."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = _early_hour_mark_session()
    for n in range(5, 32, 2):
        clock.t += 10
        rs.maybe_rescue(_with_marks(m[:n], at=(4,)), 10.0)
    clock.t += 10
    rs.maybe_rescue(_with_marks(m[:31], model=_OPUS, at=(4,)), 10.0)
    for n in range(33, len(m) + 1, 2):
        clock.t += 10
        rs.maybe_rescue(_with_marks(m[:n], at=(4,)), 10.0)
    _side_requests(rs, clock, 31, models=("claude-haiku-5-5", MODEL), tag="pairs")
    _side_requests(rs, clock, 1, tag="other")
    opus = RescueState._conversation_key({"model": _OPUS}, m)
    assert opus in rs._lost and rs._lost[opus][2] == 31
    clock.t += 10
    out, _ = rs.maybe_rescue(_with_marks(m + _edit_turn("e1", "/w/f.py"), at=(4,)), 10.0)
    assert "r1" not in _stubbed(out)


@pytest.mark.parametrize(
    "case, keep",
    [
        ("other", 9), ("forgot", 9), ("own", 0), ("forgot own", 0), ("forgot any", 9),
        ("died", 0), ("forgot died", 0), ("branch", 0),
    ],
)
def test_an_entry_the_requests_own_key_dropped_under_another_fingerprint_bounds_the_cut(
    tmp_path, monkeypatch, case, keep
):
    """A one-turn thinking change (another fingerprint) writes an entry at
    message 9 of the main transcript; parallel transcripts sharing its first
    message then fill the key's tracked entries, and it is dropped while it
    may live. A cut below 9 would kill it, and the main session's next turn
    under that budget would rebuild it, so it bounds the cut as it did while
    tracked; once it is forgotten (past the entries a key remembers having
    dropped), the newest end of one forgotten does. Not one under the
    request's own fingerprint (that one is priced as possibly read), one that
    has died, or one on another branch, nor forgetting one under the
    request's own fingerprint, unless it was folded in with those forgotten
    under any (past the fingerprints a key keeps them for)."""
    import ctx.rescue as R
    from ctx.rescue import _ANY_PREFIX, RescueState, _ConvTrack, _cumpos

    clock = _Clock()
    rs = RescueState(tmp_path, 70.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = [{"role": "user", "content": "build the parser"}] + [x for i in range(8) for x in _bash_turn(f"b{i}")]
    head = m[:8] + [{"role": "user", "content": "start over"}] if case == "branch" else m[:9]
    doc = json.loads(_body(head))
    if case not in ("own", "forgot own", "forgot any"):
        doc["thinking"] = {"type": "enabled", "budget_tokens": 31999}
    track = _ConvTrack(first=rs._first_key(m))
    rs._convs["main"] = track
    t0 = clock.t
    ultra = _req_view(head, json.dumps(doc))
    track.record(ultra, t0)
    if case.startswith("forgot"):
        monkeypatch.setattr(R, "_MAX_GONE", 1)
        track.record(_req_view(m[:13]), t0 + 1)  # the key reaches 13
    for key in list(track.entries):
        track._drop(key, track.entries.pop(key), t0 + 10)
    assert track.forgot == ({ultra.prefix: (9, t0 + 360.0)} if case.startswith("forgot") else {})
    if case == "forgot any":
        track.forgot = {_ANY_PREFIX: track.forgot.pop(ultra.prefix)}
    if case.endswith("died"):
        track.record(_req_view(m[:7]), t0 + 300)  # the key stays warm
        clock.t = t0 + 400
    else:
        clock.t = t0 + 20
    view = _req_view(m)
    assert rs._kept("main", track, view, clock.t, lambda: _cumpos(m)) == keep


@pytest.mark.parametrize("side, twice", [(True, False), (True, True), (False, False)])
def test_the_requests_own_dropped_track_bounds_the_cut_by_a_side_questions_entry(tmp_path, side, twice):
    """A proxy past its first hour. The main session reads a big file, and a
    side question (``/btw``: ``tool_choice`` none, another fingerprint) on
    its transcript writes an entry at its end; seventy subagents then drop
    the session's track. The session's Edit makes the Read dead. Its
    recreated track holds nothing of the side question's, but the dropped
    one did, and that entry may live: the cut waits, and the next side
    question still reads it, also once a request of only the first message
    has brought the track back with nothing of it and it was dropped again.
    A dropped track that held only the main fingerprint's entries bounds
    nothing: the cut is taken."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    m = [{"role": "user", "content": "Refactor the parser. " + "ctx " * 300}]
    m += _bash_turn("b0") + _read_turn("big", "/w/parser.py", 200_000) + _bash_turn("b1") + _bash_turn("b2")
    for n in range(1, len(m) + 1, 2):
        clock.t += 5
        rs.maybe_rescue(_body(m[:n]), None)
    if side:
        q = {"role": "user", "content": "btw, what does this parser return?"}
        clock.t += 5
        rs.maybe_rescue(json.dumps(json.loads(_marked(m + [q], -2, -1)) | {"tool_choice": {"type": "none"}}).encode(), None)
    key = RescueState._conversation_key({"model": MODEL}, m)
    _side_requests(rs, clock, 70, gap=1.0, models=(MODEL,))
    if twice:
        clock.t += 1
        rs.maybe_rescue(_body(m[:1]), None)
        assert key in rs._convs and not rs._convs[key].hidden
        _side_requests(rs, clock, 70, gap=1.0, models=(MODEL,), tag="again ")
    assert key not in rs._convs and key in rs._lost
    m += _edit_turn("e1", "/w/parser.py")
    clock.t += 5
    out, _ = rs.maybe_rescue(_body(m), None)
    assert (rs.last_epoch, _stubbed(out)) == ((None, set()) if side else ("break_even", {"big"}))
    rs.close()


@pytest.mark.parametrize("more, young", [(0, True), (4, True), (4, False)])
def test_a_forks_fresh_span_does_not_stand_for_the_transcripts_folded_one(tmp_path, more, young):
    """As in the test above, a plan step's hour-long entry at message 19 from
    before the restart, which the transcript's span stands for. A fork of the
    transcript that diverged at message 5 is first seen after the restart
    too, and fifteen siblings then fold the transcript's span away, not the
    fork's: that one stands only for entries up to 5, so the folded span
    still bounds the cut while the proxy is young. With four more siblings
    the folded span itself is forgotten (the fork's is still remembered),
    and the cut is bounded up to the newest end a forgotten one reached,
    while the proxy is young: once it has run longer than an entry lives,
    the plan step's entry has died, and the cut is taken."""
    from ctx.rescue import _MAX_HIDDEN_SPANS, RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    first = {"role": "user", "content": "run the migration task " + "ctx " * 500}
    say = lambda a, u: [{"role": "assistant", "content": a}, {"role": "user", "content": u}]
    m = [first] + [x for i in range(4) for x in _bash_turn(f"a{i}", 200)]
    m += _read_turn("big", "/w/schema.sql", 400_000)
    m += [x for i in range(4, 7) for x in _bash_turn(f"a{i}", 200)] + say("ok", "plan the rest")
    for n in range(1, len(m) + 1, 2):
        clock.t = 1000.0 + 10 * n
        rs.maybe_rescue(_body(m[:n], ttl="1h", model=_OPUS if n == 19 else MODEL), None)
    m += say("Plan: x.", "go")
    clock.t = 1200.0
    rs.maybe_rescue(_body(m, ttl="1h"), None)
    fork = m[:5] + say("fork", "try another way") + _bash_turn("f0", 200)
    for n in range(7, len(fork) + 1, 2):
        clock.t = 1210.0 + n
        rs.maybe_rescue(_body(fork[:n], ttl="1h"), None)
    rs.close()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    m += _bash_turn("a7", 200)
    clock.t = 1400.0
    rs.maybe_rescue(_body(m, ttl="1h"), None)
    clock.t = 1401.0
    rs.maybe_rescue(_body(fork + _bash_turn("f1", 200), ttl="1h"), None)
    for i in range(_MAX_HIDDEN_SPANS - 1 + more):
        clock.t = 1410.0 + i
        rs.maybe_rescue(_body([first] + _bash_turn(f"s{i}", 300), ttl="1h"), None)
    track = rs._convs[RescueState._conversation_key({"model": MODEL}, m)]
    assert [h.end for h in track.folded][:1] == ([len(m)] if not more else [11])
    assert (track.folded_all or (0, None))[1] == (None if not more else len(m))
    m += _edit_turn("e1", "/w/schema.sql")
    clock.t = 1450.0 if young else 1200.0 + _SETTLED
    out, _ = rs.maybe_rescue(_body(m, ttl="1h"), None)
    assert (rs.last_epoch, _stubbed(out)) == ((None, set()) if young else ("break_even", {"big"}))
    rs.close()


@pytest.mark.parametrize("evict", [True, False])
def test_a_retry_under_another_model_of_a_dropped_tracks_request_keeps_its_entry(tmp_path, evict):
    """Opus reads two files and edits one in a single turn. Its request, after
    a 250 s pause that leaves the entry before it in doubt, takes no cut and
    writes a five-minute entry at its end with the dead Read sent whole.
    Sixty-four subagents then drop Opus's track. The very same request under
    Sonnet (a fallback retry, or a tool asking both models) takes no cut
    either: the dropped track may have sent it, so its entry at the
    request's own end may live, and Opus's next turn would rebuild from the
    cut. The same with Opus's track kept, which saw the request."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    clock.t += _SETTLED
    first = {"role": "user", "content": "task: " + "context " * 6000}
    turn = [
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "/w/f.py"}},
            {"type": "tool_use", "id": "g1", "name": "Read", "input": {"file_path": "/w/g.py"}},
            {"type": "tool_use", "id": "e1", "name": "Edit",
             "input": {"file_path": "/w/f.py", "old_string": "a = 1", "new_string": "a = 2"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "r1", "content": "# /w/f.py\n" + "a = 1\n" * 1500},
            {"type": "tool_result", "tool_use_id": "g1", "content": "# /w/g.py\n" + "def g(): pass\n" * 8000},
            {"type": "tool_result", "tool_use_id": "e1", "content": "The file /w/f.py has been updated."},
        ]},
    ]
    rs.maybe_rescue(_body([first], model=_OPUS), None)
    clock.t += 250
    out, _ = rs.maybe_rescue(_body([first, *turn], model=_OPUS), None)
    assert (rs.last_epoch, _stubbed(out)) == (None, set())
    opus = RescueState._conversation_key({"model": _OPUS}, [first])
    if evict:
        _side_requests(rs, clock, 64, gap=0.1)
        assert opus not in rs._convs and opus in rs._lost
    clock.t += 5
    out, _ = rs.maybe_rescue(_body([first, *turn]), None)
    assert (rs.last_epoch, _stubbed(out)) == (None, set())
    rs.close()


def _with_budget(messages: list[dict], budget: int) -> str:
    doc = json.loads(_body(messages, ttl="1h"))
    doc["thinking"] = {"type": "enabled", "budget_tokens": budget}
    return json.dumps(doc)


@pytest.mark.parametrize("how", ["resumed", "evicted"])
def test_an_old_entry_kept_alive_by_reads_bounds_another_fingerprints_cut_past_the_first_hour(tmp_path, how):
    """A session resumed through a new proxy: its first prompt's hour-long
    request reads the entry the previous session left at its end, which
    lives an hour from then; the proxy never saw it, and only the
    transcript's span stands for it. The main line goes on past the proxy's
    first hour. The user then rewinds to that prompt and resubmits it with
    "ultrathink" (another fingerprint of the same key), and the turn edits a
    file read before the old entry: no cut below it, though the proxy is
    past its first hour, for the next turn under the first budget would read
    it. The same in a proxy that has run for hours, where subagents dropped
    the main track before that prompt, and its recreated track's span
    stands for the entry the read kept alive."""
    from ctx.rescue import RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    if how == "evicted":
        clock.t += 20_000.0
    start = clock.t
    say = lambda a, u: [{"role": "assistant", "content": a}, {"role": "user", "content": u}]
    m = [{"role": "user", "content": "Main task. " + "ctx " * 400}]
    m += _read_turn("r1", "/w/big.py", 60_000) + _bash_turn("b1") + say("done", "prompt 1")
    if how == "evicted":
        rs.maybe_rescue(_with_budget(m, 4000).encode(), None)
        _side_requests(rs, clock, 64, gap=0.5)
        assert RescueState._conversation_key({"model": MODEL}, m) in rs._lost
    m += say("answer 1", "prompt 2")
    clock.t = start + 300
    rs.maybe_rescue(_with_budget(m, 4000).encode(), None)
    x = list(m)
    for t in range(500, 3701, 200):
        clock.t = start + t
        x += _bash_turn(f"m{t}")
        rs.maybe_rescue(_with_budget(x, 4000).encode(), None)
        assert rs.last_epoch is None
    b = m[:8] + [{"role": "user", "content": "ultrathink: prompt 2, reworded"}]
    clock.t = start + 3800
    rs.maybe_rescue(_with_budget(b, 32_000).encode(), None)
    b += _edit_turn("e9", "/w/big.py")
    clock.t = start + 3810
    out, _ = rs.maybe_rescue(_with_budget(b, 32_000).encode(), None)
    assert (rs.last_epoch, _stubbed(out)) == (None, set())
    rs.close()


@pytest.mark.parametrize("young", [True, False])
@pytest.mark.parametrize("readers", ["another", "own", "none", "another, long ago", "many"])
@pytest.mark.parametrize("where", ["span", "folded", "folded away"])
def test_a_spans_readers_decide_whether_it_bounds_another_fingerprints_cut_past_the_first_hour(
    tmp_path, young, readers, where
):
    """A fresh span of the request's own key (entries from before the proxy
    started) stands for entries under any model while the proxy is young.
    Past its first hour, another model's have died, and one lives only where
    a request through the proxy read it since: it bounds the cut of a request
    under another fingerprint if one under another read it within the hour
    (past sixteen prefixes, any did), never for one read only under the
    request's own. The same for a span folded away, and for one forgotten
    past those."""
    from ctx.rescue import (
        _MAX_SPAN_READERS,
        RescueState,
        _ConvTrack,
        _cumpos,
        _Hidden,
        _note_reader,
    )

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    clock.t += 100.0 if young else _SETTLED + 2000
    now = clock.t
    m = [{"role": "user", "content": "build the parser"}] + [x for i in range(8) for x in _bash_turn(f"b{i}")]
    view = _req_view(m[:9])
    other = json.loads(_body(m[:9]))
    other["thinking"] = {"type": "enabled", "budget_tokens": 31999}
    other = _req_view(m[:9], json.dumps(other)).prefix
    span = _Hidden(7, list(view.chain[:8]), now - 50, True)
    when = now - 3700 if readers.endswith("long ago") else now - 50
    for p in {"another": [other], "own": [view.prefix], "none": [], "another, long ago": [other],
              "many": [f"p{i}" for i in range(_MAX_SPAN_READERS + 1)]}[readers]:
        _note_reader(span.readers, p, when)
    if readers == "many":
        _note_reader(span.readers, view.prefix, when)
        assert set(span.readers) == {"*", view.prefix}
    track = _ConvTrack(first=rs._first_key(m))
    if where == "span":
        track.hidden = [span]
    elif where == "folded":
        track.folded = [span]
    else:
        # Forgotten, one may sit at any end up to the newest, the request's
        # own included (a retry of the one that wrote it).
        track.folded_all = (span.last, 9)
        track.folded_readers = dict(span.readers)
    track.last = now - 50
    rs._convs["main"] = track
    bounded = young or readers in ("another", "many")
    keep = 9 if where == "folded away" else 7
    assert rs._kept("main", track, view, now, lambda: _cumpos(m[:9])) == (keep if bounded else 0)


def test_a_read_notes_its_prefix_on_the_spans_and_forgotten_ends_it_may_reach():
    """A request's reads keep alive what the proxy never saw or forgot that
    they may reach: each span it may read notes the request's prefix, and so
    do the spans a key forgot it folded away while one may live; a forgotten
    dropped entry under its prefix, or under any, lives an hour from the
    read, as its lifetime is not known. A breakpoint exactly on such an end
    may have read an entry written for an hour: it may live that long."""
    from ctx.rescue import _ANY_PREFIX, _ConvTrack, _Hidden

    t = _bash_transcript()
    view = _req_view(t[:9], _body(t[:9], ttl="1h"))
    track = _ConvTrack()
    track.last, track.life = 1490.0, 3600.0
    span = _Hidden(7, list(view.chain[:8]), 1000.0, True)
    track.hidden = [span]
    track.folded_all = (1000.0, 5)
    track.forgot = {view.prefix: (7, 2000.0), "other": (7, 2000.0), _ANY_PREFIX: (3, 2000.0)}
    track.record(view, 1500.0, hidden=[span])
    assert span.readers == {view.prefix: 1500.0} and span.last == 1500.0
    assert track.folded_readers == {view.prefix: 1500.0}
    assert track.forgot == {view.prefix: (7, 5160.0), "other": (7, 2000.0), _ANY_PREFIX: (3, 5160.0)}
    # Out of reach (more than 20 positions past the newest), nothing moves.
    far = _req_view(t[:31], _body(t[:31], ttl="1h"))
    track.forgot = {far.prefix: (7, 2000.0)}
    track.folded_readers = {}
    track.record(far, 1600.0)
    assert track.forgot == {far.prefix: (7, 2000.0)} and track.folded_readers == {}
    # Folded away or forgotten past the hour one could live, a read keeps
    # nothing alive; one a read since kept alive, it does.
    track.folded_all, track.folded_readers = (1600.0 - 3700.0, 5), {}
    track.forgot = {view.prefix: (7, 1500.0)}
    track.record(view, 1600.0)
    assert track.folded_readers == {} and track.forgot == {view.prefix: (7, 1500.0)}
    track.folded_readers = {"other": 1590.0}
    track.record(view, 1610.0)
    assert track.folded_readers == {"other": 1590.0, view.prefix: 1610.0}
    # A five-minute breakpoint exactly on a forgotten end: it surely lives
    # five minutes, and may live an hour.
    five = _req_view(t[:7], _body(t[:7]))
    for forgot, hi in (({five.prefix: (9, 3000.0)}, 3600.0), ({}, 300.0)):
        track = _ConvTrack()
        track.last, track.life, track.forgot = 1490.0, 3600.0, dict(forgot)
        track.record(five, 1500.0)
        entry = track.entries[(7, five.chain[7], five.prefix)]
        assert (entry.lo, entry.hi) == (300.0, hi)


def test_span_readers_make_room_for_new_ones_and_follow_spans_folded_away(monkeypatch):
    """Past sixteen prefixes that may still keep an entry alive, a span counts
    as read under any; those whose read can no longer keep one alive make
    room first. A span folded away and then forgotten hands its readers to
    the key's forgotten ones."""
    import ctx.rescue as R
    from ctx.rescue import (
        _ANY_PREFIX,
        _MAX_SPAN_READERS,
        _ConvTrack,
        _Hidden,
        _note_reader,
    )

    readers: dict[str, float] = {}
    for i in range(_MAX_SPAN_READERS):
        _note_reader(readers, f"old{i}", 0.0)
    _note_reader(readers, "new", 5000.0)
    assert readers == {"new": 5000.0}
    for i in range(_MAX_SPAN_READERS):
        _note_reader(readers, f"p{i}", 5001.0)
    assert readers == {_ANY_PREFIX: 5001.0}
    monkeypatch.setattr(R, "_MAX_HIDDEN_SPANS", 1)
    monkeypatch.setattr(R, "_MAX_FOLDED_SPANS", 0)
    track = _ConvTrack()
    a, b = _Hidden(5, [0] * 6, 100.0, True, {"p": 90.0}), _Hidden(7, [0] * 8, 200.0, True)
    track._add_span(a)
    track._add_span(b)
    assert track.hidden == [b] and track.folded == []
    assert (track.folded_all, track.folded_readers) == ((100.0, 5), {"p": 90.0})


def test_a_request_that_may_read_a_span_folded_away_notes_its_prefix(tmp_path):
    """Seventeen transcripts sharing the main one's first message fold its
    span (entries from before the proxy started) away. The main session's
    next request may read it: it notes its prefix and time there as on a
    span kept apart, so that a request under another fingerprint past the
    proxy's first hour still counts what the read kept alive."""
    from ctx.rescue import _MAX_HIDDEN_SPANS, RescueState

    clock = _Clock()
    rs = RescueState(tmp_path, 0.0, break_even=True, clock=clock)
    first = {"role": "user", "content": "run the migration task " + "ctx " * 500}
    m = [first] + [x for i in range(4) for x in _bash_turn(f"a{i}", 200)]
    clock.t += 100
    rs.maybe_rescue(_body(m, ttl="1h"), None)
    for i in range(_MAX_HIDDEN_SPANS):
        clock.t += 1
        rs.maybe_rescue(_body([first] + _bash_turn(f"s{i}", 300), ttl="1h"), None)
    track = rs._convs[RescueState._conversation_key({"model": MODEL}, m)]
    assert [h.end for h in track.folded] == [len(m)]
    clock.t += 5
    m += _bash_turn("a4", 200)
    rs.maybe_rescue(_body(m, ttl="1h"), None)
    assert track.folded[0].readers == {_req_view(m).prefix: clock.t} and track.folded[0].last == clock.t
    rs.close()


def _advisor_usage(top_1h: int, advisor_1h: int) -> dict:
    """Usage as the advisor tool reports it: top-level counters sum the
    executor's iterations (each re-sends the growing conversation), and
    ``iterations`` itemizes those and the advisor's own sub-inference."""
    return {
        "input_tokens": 9_000, "cache_read_input_tokens": 100_000, "cache_creation_input_tokens": 4_000,
        "output_tokens": 700,
        "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": top_1h},
        "iterations": [
            {"type": "message", "input_tokens": 3_000, "cache_read_input_tokens": 30_000,
             "cache_creation_input_tokens": 4_000, "output_tokens": 100,
             "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": top_1h}},
            {"type": "advisor_message", "model": "claude-opus-5-5", "input_tokens": 40_000,
             "cache_read_input_tokens": 0, "cache_creation_input_tokens": advisor_1h, "output_tokens": 500,
             "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": advisor_1h}},
            {"type": "message", "input_tokens": 6_000, "cache_read_input_tokens": 70_000,
             "cache_creation_input_tokens": 0, "output_tokens": 100,
             "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}},
        ],
    }


@pytest.mark.parametrize("top_1h, advisor_1h", [(4_000, 0), (0, 3_000)])
@pytest.mark.parametrize("cut", [None, "after_advisor"])
def test_the_proxy_reads_a_responses_own_usage_not_its_iterations(top_1h, advisor_1h, cut):
    """A response that ran the advisor tool (or a server tool's loop) sums its
    executor iterations' counters at the top level and itemizes each in
    ``usage.iterations``, the advisor's own included. The hour-long write
    rescue goes by is the top-level one, in a JSON body or a stream fed in
    small chunks, the stream cut short too; and the prompt's size is the last
    executor iteration's (76,000 tokens here), not the sum, nor the
    advisor's."""
    from ctx.proxy import _budget_pct, _usage_from_json, _UsageScanner

    u = _advisor_usage(top_1h, advisor_1h)
    start = dict(u, output_tokens=1)
    del start["iterations"]
    events = [
        ("message_start", {"type": "message_start", "message": {"model": MODEL, "usage": start}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {
            "type": "text_delta", "text": 'quoting "usage": {"input_tokens": 5}'}}),
        ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 600, "iterations": u["iterations"][:2]}}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                           "usage": {"output_tokens": 700, "iterations": u["iterations"]}}),
    ]
    if cut:
        events = events[:3]
    stream = b"".join(f"event: {n}\r\ndata: {json.dumps(d)}\r\n\r\n".encode() for n, d in events)
    scanner = _UsageScanner()
    for i in range(0, len(stream), 37):
        scanner.feed(stream[i:i + 37])
    flat, hour, prompt = _usage_from_json(json.dumps({"usage": u}).encode())
    assert hour == scanner.written_1h == top_1h
    assert prompt == 76_000 and scanner.prompt == (37_000 if cut else 76_000)
    assert flat == {k: u[k] for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                                      "cache_read_input_tokens")}
    assert scanner.usage == dict(flat, output_tokens=600 if cut else 700)
    assert _budget_pct(MODEL, flat, False, prompt) == 38.0
    assert _budget_pct(MODEL, flat, False) == 56.5  # the top-level sum, without iterations


def test_a_stream_line_too_long_to_carry_usage_is_dropped_not_buffered(monkeypatch):
    """A huge content line (a server tool's result arrives whole) is not
    buffered whole: the scanner drops it as it grows and reads the usage
    after it."""
    import ctx.proxy as P
    from ctx.proxy import _UsageScanner

    monkeypatch.setattr(P, "_MAX_SSE_LINE", 100)
    scanner = _UsageScanner()
    big = b'data: {"type":"content_block_start","content_block":{"text":"' + b"x" * 500 + b'","usage":1}}\n\n'
    tail = b'data: {"type":"message_delta","usage":{"output_tokens":7,"input_tokens":3}}\n\n'
    for i in range(0, len(big + tail), 50):
        scanner.feed((big + tail)[i:i + 50])
        assert len(scanner._line) <= 100 + 50
    assert scanner.usage == {"output_tokens": 7, "input_tokens": 3}


@pytest.mark.parametrize("eol", [b"\n", b"\r\n", b"\r"], ids=["lf", "crlf", "cr"])
@pytest.mark.parametrize("split_data", [False, True], ids=["one-line", "multi-line"])
@pytest.mark.parametrize("step", [1, 7, 4096])
def test_the_proxy_reads_usage_from_every_sse_framing(eol, split_data, step):
    """SSE ends a line at CRLF, LF or a lone CR, and an event's data may span
    several ``data:`` lines that join with LF: a gateway that re-frames the
    stream so still has its usage read, the hour-long write and the prompt
    too, whatever the chunks (a CRLF split between two of them is one line
    end), and an event the stream leaves unterminated counts when it ends."""
    from ctx.proxy import _UsageScanner

    u = _advisor_usage(4_000, 0)
    start = dict(u, output_tokens=1)
    del start["iterations"]
    events = [
        ("message_start", {"type": "message_start", "message": {"model": MODEL, "usage": start}}),
        ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 700, "iterations": u["iterations"]}}),
    ]

    def frame(name, data, last):
        text = json.dumps(data, indent=1 if split_data else None).encode()
        lines = [b"event: " + name.encode(), *(b"data: " + part for part in text.split(b"\n"))]
        return eol.join(lines) + (b"" if last else eol + eol)

    for unterminated in (False, True):
        stream = b"".join(frame(n, d, unterminated and i == len(events) - 1) for i, (n, d) in enumerate(events))
        scanner = _UsageScanner()
        for i in range(0, len(stream), step):
            scanner.feed(stream[i:i + step])
        scanner.finish()
        assert scanner.written_1h == 4_000 and scanner.prompt == 76_000
        assert scanner.usage["output_tokens"] == 700 and scanner.usage["input_tokens"] == u["input_tokens"]


def _sse_reference_usage(stream: bytes) -> tuple[dict, int | None]:
    """Usage as the event-stream spec frames a terminated stream: one BOM
    dropped, CRLF, LF or a lone CR ending each line, an event's data lines
    joined with LF, a blank line dispatching it."""
    import re

    from ctx.proxy import _UsageScanner

    if stream.startswith(b"\xef\xbb\xbf"):
        stream = stream[3:]
    ref = _UsageScanner()
    data: list[bytes] = []
    for line in re.split(rb"\r\n|\r|\n", stream)[:-1]:
        if not line:
            if data:
                ref._event(b"\n".join(data))
            data = []
        elif line.startswith(b"data:") or line == b"data":
            value = line[5:]
            data.append(value[1:] if value[:1] == b" " else value)
    return ref.usage, ref.written_1h


@pytest.mark.parametrize("seed", range(60))
def test_the_usage_scanner_frames_mixed_line_ends_and_a_bom_as_sse_does(seed):
    """Line ends may differ line by line (a CRLF data line, then an LF blank
    line), a BOM may open the stream, and chunks may split anywhere, down to
    a chunk that is only the LF of a CRLF followed by one opening with LF:
    the scanner reads what the spec's framing reads."""
    import itertools
    import random

    from ctx.proxy import _UsageScanner

    rng = random.Random(seed)
    eols = [b"\n", b"\r\n", b"\r"]
    u = _advisor_usage(4_000 + seed, 0)
    start = dict(u, output_tokens=1)
    del start["iterations"]
    events = [
        {"type": "message_start", "message": {"model": MODEL, "usage": start}},
        {"type": "content_block_delta", "delta": {"text": "x" * rng.randrange(0, 50)}},
        {"type": "message_delta", "usage": {"output_tokens": 700 + seed}},
    ]
    stream = b"\xef\xbb\xbf" if rng.random() < 0.5 else b""
    for ev in events:
        text = json.dumps(ev, indent=1 if rng.random() < 0.5 else None).encode()
        # A gateway may drop event lines: data then opens the stream.
        lines = [b"event: " + ev["type"].encode()] if rng.random() < 0.5 else []
        if rng.random() < 0.3:
            lines.append(b": a comment")
        lines += [b"data: " + part for part in text.split(b"\n")]
        for line in lines:
            eol = rng.choice(eols)
            stream += line + eol
        # After a lone CR, an LF would only complete its CRLF.
        stream += rng.choice(eols[1:] if eol == b"\r" else eols)
    want = _sse_reference_usage(stream)
    assert want[0]["output_tokens"] == 700 + seed and want[1] == 4_000 + seed
    for _ in range(5):
        cuts = sorted(rng.sample(range(len(stream) + 1), rng.randrange(1, 60)))
        # Chunks of one byte around every CR, so an LF may come alone.
        cuts += [i for i, b in enumerate(stream) if b == 13] + [i + 1 for i, b in enumerate(stream) if b == 13]
        cuts = sorted(set(cuts) | {0, len(stream)})
        scanner = _UsageScanner()
        for a, b in itertools.pairwise(cuts):
            scanner.feed(stream[a:b])
            if rng.random() < 0.1:
                scanner.feed(b"")
        scanner.finish()
        assert (scanner.usage, scanner.written_1h) == want


def test_a_chunk_that_ends_one_event_and_opens_a_line_too_long_keeps_the_event(monkeypatch):
    """A line too long to carry usage is dropped, but the lines before it in
    the same chunk end their event first: message_start's usage is read."""
    import ctx.proxy as P
    from ctx.proxy import _UsageScanner

    monkeypatch.setattr(P, "_MAX_SSE_LINE", 100)
    start = b'data: {"type":"message_start","message":{"usage":{"input_tokens":3,"cache_read_input_tokens":90}}}\n\n'
    big = b'data: {"type":"content_block_delta","delta":{"text":"' + b"x" * 500
    scanner = _UsageScanner()
    scanner.feed(start + big)
    scanner.feed(b'"}}\n\ndata: {"type":"message_delta","usage":{"output_tokens":7}}\n\n')
    scanner.finish()
    assert scanner.usage == {"input_tokens": 3, "cache_read_input_tokens": 90, "output_tokens": 7}


def test_the_window_file_takes_the_last_iterations_prompt(tmp_path):
    """The observer's window file reports the prompt's size the same way:
    the last executor iteration's when the response itemizes them."""
    from ctx.proxy import _Observer

    obs = _Observer(tmp_path, "ws")
    usage = {"input_tokens": 9_000, "cache_read_input_tokens": 100_000, "cache_creation_input_tokens": 4_000}
    obs.record(path="/v1/messages", status=200, req_obs={"model": MODEL}, usage=usage, beta_1m_header=False,
               prompt=76_000)
    window = json.loads((tmp_path / "window.json").read_text())
    assert window["last_input_tokens"] == 76_000 and window["budget_pct"] == 38.0
    obs.record(path="/v1/messages", status=200, req_obs={"model": MODEL}, usage=usage, beta_1m_header=False)
    window = json.loads((tmp_path / "window.json").read_text())
    assert window["last_input_tokens"] == 113_000


@pytest.mark.parametrize(
    "last, prompt",
    [
        # The advisor's own sub-inference and a compaction's are not the
        # conversation: the executor iteration before them gives its size.
        ("advisor_message", 33_000),
        ("compaction", 33_000),
        # A server-side fallback's iteration sent the conversation to
        # another model: its prompt is the conversation's.
        ("fallback_message", 50_000),
        ("message", 50_000),
    ],
)
def test_the_prompt_is_the_last_iteration_that_sent_the_conversation(last, prompt):
    from ctx.proxy import _usage_parts

    u = {
        "input_tokens": 9_000, "cache_read_input_tokens": 70_000, "cache_creation_input_tokens": 4_000,
        "iterations": [
            {"type": "message", "input_tokens": 3_000, "cache_read_input_tokens": 30_000},
            {"type": last, "input_tokens": 6_000, "cache_read_input_tokens": 40_000,
             "cache_creation_input_tokens": 4_000},
        ],
    }
    flat, hour, got = _usage_parts(u)
    assert got == prompt and hour is None
    assert flat == {"input_tokens": 9_000, "cache_read_input_tokens": 70_000, "cache_creation_input_tokens": 4_000}
    # Without an itemization the caller falls back to the top-level sum.
    assert _usage_parts({k: v for k, v in u.items() if k != "iterations"})[2] is None


@pytest.mark.parametrize("stream", [False, True])
def test_a_conversations_fullness_is_its_last_iterations_prompt_through_the_proxy(tmp_path, stream):
    """Through the relay: a response that ran the advisor tool reports the
    conversation's fullness from its last executor iteration's prompt
    (76,000 tokens, 38% of the 200k budget), both to rescue, which opens
    threshold epochs on it, and to the window file, not from the top-level
    sum (56.5%)."""
    import http.client
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from ctx.proxy import _make_server

    u = _advisor_usage(4_000, 0)

    class _Upstream(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if stream:
                start = {k: v for k, v in u.items() if k != "iterations"}
                events = [
                    ("message_start", {"type": "message_start", "message": {"model": MODEL, "usage": start}}),
                    ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 700,
                                                                          "iterations": u["iterations"]}}),
                    ("message_stop", {"type": "message_stop"}),
                ]
                resp = b"".join(f"event: {n}\ndata: {json.dumps(d)}\n\n".encode() for n, d in events)
                ctype = "text/event-stream"
            else:
                resp = json.dumps({"model": MODEL, "usage": u}).encode()
                ctype = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    srv = _make_server(0, f"http://127.0.0.1:{up.server_address[1]}", tmp_path / "state", "ws",
                       rescue_break_even=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        doc = json.loads(_body(_bash_transcript()[:5], ttl="1h"))
        doc["stream"] = stream
        payload = json.dumps(doc).encode()
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        conn.request("POST", "/v1/messages", body=payload,
                     headers={"Content-Type": "application/json", "Content-Length": str(len(payload))})
        conn.getresponse().read()
        conn.close()
        window = tmp_path / "state" / "window.json"
        deadline = time.monotonic() + 5
        while not window.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        (track,) = srv.ctx_rescue._convs.values()
        assert track.pct == 38.0
        w = json.loads(window.read_text())
        assert (w["last_input_tokens"], w["budget_pct"]) == (76_000, 38.0)
    finally:
        srv.shutdown(); srv.server_close(); up.shutdown(); up.server_close()
