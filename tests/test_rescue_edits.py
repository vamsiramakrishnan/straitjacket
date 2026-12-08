"""Acceptance tests for Slice 4: supersession-aware edit & stale-read compaction
in ``ctx.rescue`` and ``edit_diffs`` support in ``ctx.checkpoint``.

Covers:
- Superseded pre-edit Read / view_file tool_results (lower 512 B threshold,
  path normalization, failed edits do not supersede, partial reads do not
  supersede full reads, post-edit reads stay intact).
- Bulky edit tool_use compaction (Edit unified-diff summary <=320 chars,
  Write summary + head/tail hint, MultiEdit list preservation, NotebookEdit,
  replace_file_content, write_to_file, apply_patch, ctx_edit, str_replace_editor).
- Schema-valid field types and preservation-before-elision (elided/<sha>.json
  and store blob handles).
- Resolved failed edit pairs (both failed tool_use and is_error=True
  tool_result elided only after a subsequent successful edit to the same file).
- Epoch latching & prefix stability (Prompt-Cache Law), rescue.json legacy
  compatibility, restart fidelity, determinism, and private-path safety.
- One-shot ``compact_transcript_edits`` helper (idempotency + measured savings).
- ``create_checkpoint(..., edit_diffs=...)`` pinning against GC and rendering.
"""

from __future__ import annotations

import json
import re

import pytest


def _tu(tid: str, name: str, inp: dict) -> dict:
    return {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}],
    }


def _tr(tid: str, text: str, *, is_error: bool = False) -> dict:
    block: dict = {"type": "tool_result", "tool_use_id": tid, "content": text}
    if is_error:
        block["is_error"] = True
    return {"role": "user", "content": [block]}


def _code_block(prefix: str, n_lines: int = 40) -> str:
    return "\n".join(
        f"def {prefix}_fn_{i}(x: int) -> int: return x + {i}  # padding line {i}"
        for i in range(n_lines)
    )


# --------------------------------------------------- superseded pre-edit Reads
def test_superseded_pre_edit_read_elided_below_normal_threshold_with_path_norm(tmp_path):
    from ctx.rescue import compact_transcript_edits

    pre_edit_body = "# module header\n" + ("x = 1234567890\n" * 45)  # ~690 B: >=512, <1024
    assert 512 <= len(pre_edit_body.encode()) < 1024

    msgs = [
        {"role": "user", "content": "fix bug in app.py"},
        _tu("u1", "Read", {"file_path": "./src/app.py"}),
        _tr("u1", pre_edit_body),
        _tu("u2", "Edit", {
            "file_path": "src//sub/../app.py",
            "old_string": "x = 1234567890",
            "new_string": "x = 9999999999",
        }),
        _tr("u2", "Edited src/app.py successfully."),
    ]
    orig_json = json.dumps(msgs)

    out, stats = compact_transcript_edits(msgs, tmp_path, keep_recent=4, min_block_bytes=1024)
    # Input never mutated in-place
    assert json.dumps(msgs) == orig_json
    assert stats["superseded_reads_elided"] == 1
    assert stats["blocks_elided"] >= 1

    stub = out[2]["content"][0]["content"]
    assert "superseded by later edit to app.py; pre-edit bytes preserved" in stub
    assert "sha256:" in stub
    assert "\n" not in stub

    # Verbatim pre-edit bytes preserved on disk BEFORE elision
    elided_txts = list((tmp_path / "elided").glob("*.txt"))
    assert len(elided_txts) == 1
    assert elided_txts[0].read_text(encoding="utf-8") == pre_edit_body


def test_superseded_read_guards_tiny_different_file_basename_collision_and_failed_edit(tmp_path):
    from ctx.rescue import compact_transcript_edits

    body_700 = "line = 1\n" * 80  # 720 bytes
    tiny_body = "a = 1\n" * 10  # 60 bytes (< 512)

    msgs = [
        {"role": "user", "content": "inspect"},
        # 1. Tiny read (<512 B) before successful edit -> NOT elided
        _tu("u1", "Read", {"file_path": "src/tiny.py"}),
        _tr("u1", tiny_body),
        _tu("u2", "Edit", {"file_path": "src/tiny.py", "old_string": "a = 1", "new_string": "a = 2"}),
        _tr("u2", "ok"),
        # 2. Same basename in different dir (a/init.py vs b/init.py) -> NOT superseded
        _tu("u3", "Read", {"file_path": "a/init.py"}),
        _tr("u3", body_700),
        _tu("u4", "Edit", {"file_path": "b/init.py", "old_string": "x", "new_string": "y"}),
        _tr("u4", "ok"),
        # 3. Read before FAILED edit (is_error=True) -> NOT superseded
        _tu("u5", "Read", {"file_path": "src/fail_target.py"}),
        _tr("u5", body_700),
        _tu("u6", "Edit", {"file_path": "src/fail_target.py", "old_string": "nope", "new_string": "yes"}),
        _tr("u6", "Error: old_string not found", is_error=True),
        # 4. Post-edit Read (happened AFTER the edit) -> NOT superseded
        _tu("u7", "Read", {"file_path": "src/tiny.py"}),
        _tr("u7", body_700),
    ]

    out, stats = compact_transcript_edits(msgs, tmp_path, keep_recent=20, min_block_bytes=1024)
    assert stats["superseded_reads_elided"] == 0
    assert out[2]["content"][0]["content"] == tiny_body
    assert out[6]["content"][0]["content"] == body_700
    assert out[10]["content"][0]["content"] == body_700
    assert out[14]["content"][0]["content"] == body_700


def test_later_full_read_supersedes_earlier_read_but_partial_read_does_not(tmp_path):
    from ctx.rescue import compact_transcript_edits

    body_a = "alpha = 1\n" * 70  # 700 B
    body_b = "beta = 2\n" * 70

    msgs = [
        {"role": "user", "content": "read files"},
        # Full Read of f1 followed by partial Read of f1 -> earlier NOT superseded
        _tu("u1", "Read", {"file_path": "src/f1.py"}),
        _tr("u1", body_a),
        _tu("u2", "Read", {"file_path": "src/f1.py", "offset": 10, "limit": 20}),
        _tr("u2", "partial snippet"),
        # Partial view_file of f2 followed by full view_file of f2 -> earlier IS superseded
        _tu("u3", "view_file", {"AbsolutePath": "/ws/src/f2.py", "StartLine": 1, "EndLine": 40}),
        _tr("u3", body_b),
        _tu("u4", "view_file", {"AbsolutePath": "/ws/src/f2.py"}),
        _tr("u4", body_b + "extra\n"),
    ]

    out, stats = compact_transcript_edits(msgs, tmp_path, keep_recent=10, min_block_bytes=1024)
    # f1 full read preserved (only followed by partial read)
    assert out[2]["content"][0]["content"] == body_a
    # f2 earlier read superseded by later full view_file
    assert "superseded by later read of f2.py" in out[6]["content"][0]["content"]
    # Latest full view_file of f2 itself preserved
    assert out[8]["content"][0]["content"] == body_b + "extra\n"
    assert stats["superseded_reads_elided"] == 1


def test_a_read_of_a_pdf_page_range_is_partial(tmp_path):
    """Claude Code reads a PDF past ten pages a range at a time: pages 21-40
    supersede neither pages 1-20 nor an earlier Read of the whole PDF."""
    from ctx.rescue import _classify_tool, compact_transcript_edits

    assert _classify_tool("Read", {"file_path": "/w/spec.pdf", "pages": "21-40"}) == ("read", False, True)
    msgs = [
        {"role": "user", "content": "read spec.pdf and small.pdf"},
        _tu("u1", "Read", {"file_path": "/w/spec.pdf", "pages": "1-20"}),
        _tr("u1", "page text\n" * 300),
        _tu("u2", "Read", {"file_path": "/w/spec.pdf", "pages": "21-40"}),
        _tr("u2", "more text\n" * 300),
        _tu("u3", "Read", {"file_path": "/w/small.pdf"}),
        _tr("u3", "small text\n" * 300),
        _tu("u4", "Read", {"file_path": "/w/small.pdf", "pages": "2-3"}),
        _tr("u4", "pages two and three\n" * 100),
    ]
    out, stats = compact_transcript_edits(msgs, tmp_path, keep_recent=20, min_block_bytes=1024)
    assert stats["superseded_reads_elided"] == 0
    assert out == msgs


def test_apply_patch_and_str_replace_editor_correlate_supersession(tmp_path):
    from ctx.rescue import compact_transcript_edits

    body = "value = 42\n" * 70  # 770 B
    patch_text = (
        "*** Begin Patch\n"
        "*** Update File: src/patched.py\n"
        "@@ -1,3 +1,3 @@\n"
        "-value = 42\n"
        "+value = 43\n"
        "*** End Patch\n"
    )
    msgs = [
        {"role": "user", "content": "patch and replace"},
        _tu("u1", "Read", {"file_path": "src/patched.py"}),
        _tr("u1", body),
        _tu("u2", "apply_patch", {"input": patch_text}),
        _tr("u2", "Patched src/patched.py"),
        _tu("u3", "str_replace_editor", {"command": "view", "path": "src/sre.py"}),
        _tr("u3", body),
        _tu("u4", "str_replace_editor", {
            "command": "str_replace",
            "path": "src/sre.py",
            "old_str": "value = 42",
            "new_str": "value = 99",
        }),
        _tr("u4", "Replaced"),
    ]

    out, stats = compact_transcript_edits(msgs, tmp_path, keep_recent=10, min_block_bytes=1024)
    assert "superseded by later edit to patched.py" in out[2]["content"][0]["content"]
    assert "superseded by later edit to sre.py" in out[6]["content"][0]["content"]
    assert stats["superseded_reads_elided"] == 2


# -------------------------------------------- bulky tool_use edit compaction
def test_edit_write_multiedit_tool_use_compaction_preserves_schema_and_verbatim_json(tmp_path):
    from ctx.rescue import compact_transcript_edits
    from ctx.store import Store

    old_code = _code_block("old", 40)
    new_code = old_code.replace("return x + 5", "return x * 5").replace("return x + 12", "return x * 12")
    write_body = "#!/usr/bin/env python3\n" + _code_block("written", 45) + "\n# EOF marker\n"
    multi_old_a = _code_block("ma", 15)
    multi_new_a = multi_old_a.replace("return x + 1  # padding line 1", "return x + 100  # padding line 1")

    edit_inp = {
        "file_path": "src/service.py",
        "old_string": old_code,
        "new_string": new_code,
        "replace_all": False,
    }
    write_inp = {"file_path": "src/generated.py", "content": write_body}
    multiedit_inp = {
        "file_path": "src/multi.py",
        "edits": [
            {"old_string": multi_old_a, "new_string": multi_new_a},
            {"old_string": "k = 1", "new_string": "k = 2"},
        ],
    }

    msgs = [
        {"role": "user", "content": "implement feature"},
        _tu("e1", "Edit", edit_inp),
        _tr("e1", "ok"),
        _tu("e2", "Write", write_inp),
        _tr("e2", "ok"),
        _tu("e3", "MultiEdit", multiedit_inp),
        _tr("e3", "ok"),
        # Recent tail (protected by keep_recent=2)
        _tu("b1", "Bash", {"command": "pytest -q"}),
        _tr("b1", "10 passed"),
        _tu("b2", "Bash", {"command": "git status"}),
        _tr("b2", "clean"),
    ]

    store = Store("ws_rescue_edits_test", state_root=tmp_path / "store")
    try:
        out, stats = compact_transcript_edits(
            msgs, tmp_path / "state", store=store, keep_recent=2, min_block_bytes=512
        )
        assert stats["tool_uses_elided"] == 3
        assert stats["bytes_saved"] > 4000

        # 1. Edit: schema valid, file_path/replace_all preserved, unified diff <=320 chars
        out_edit = out[1]["content"][0]["input"]
        assert set(out_edit.keys()) == set(edit_inp.keys())
        assert out_edit["file_path"] == "src/service.py"
        assert out_edit["replace_all"] is False
        assert isinstance(out_edit["old_string"], str)
        assert isinstance(out_edit["new_string"], str)
        assert "+2/-2 lines" in out_edit["new_string"]
        assert "return x * 5" in out_edit["new_string"]
        # Diff preview portion capped at <= 320 chars
        header, _, preview = out_edit["new_string"].partition("\n")
        assert len(preview) <= 320
        m_blob = re.search(r"blob:([0-9a-f]{12})", header)
        assert m_blob, header
        recovered_edit = json.loads(store.get_blob(m_blob.group(1)).decode("utf-8"))
        assert recovered_edit == edit_inp

        # 2. Write: schema valid, file_path preserved, summary + header hint
        out_write = out[3]["content"][0]["input"]
        assert set(out_write.keys()) == set(write_inp.keys())
        assert out_write["file_path"] == "src/generated.py"
        assert isinstance(out_write["content"], str)
        assert "[ctx rescue: Write content elided (" in out_write["content"]
        assert "#!/usr/bin/env python3" in out_write["content"]
        assert "# EOF marker" in out_write["content"]
        m_wblob = re.search(r"blob:([0-9a-f]{12})", out_write["content"])
        assert m_wblob
        assert json.loads(store.get_blob(m_wblob.group(1)).decode("utf-8")) == write_inp

        # 3. MultiEdit: list structure valid, bulky entry compacted, tiny entry intact
        out_multi = out[5]["content"][0]["input"]
        assert set(out_multi.keys()) == set(multiedit_inp.keys())
        assert out_multi["file_path"] == "src/multi.py"
        assert isinstance(out_multi["edits"], list) and len(out_multi["edits"]) == 2
        assert "+1/-1 lines" in out_multi["edits"][0]["new_string"]
        assert out_multi["edits"][1] == {"old_string": "k = 1", "new_string": "k = 2"}

        # 4. Every elided tool_use input ALSO persisted verbatim to elided/<sha>.json
        elided_jsons = list((tmp_path / "state" / "elided").glob("*.json"))
        assert len(elided_jsons) == 3
        recovered_all = [json.loads(p.read_text(encoding="utf-8")) for p in elided_jsons]
        assert edit_inp in recovered_all
        assert write_inp in recovered_all
        assert multiedit_inp in recovered_all

        # 5. Non-edit Bash tool_uses untouched
        assert out[7]["content"][0]["input"] == {"command": "pytest -q"}
        assert out[9]["content"][0]["input"] == {"command": "git status"}
    finally:
        store.close()


def test_other_edit_tools_compacted_with_schema_valid_types(tmp_path):
    from ctx.rescue import compact_transcript_edits

    big_a = _code_block("alpha", 30)
    big_b = big_a.replace("return x + 2  # padding line 2", "return x + 200  # padding line 2")
    big_patch = (
        "*** Begin Patch\n*** Update File: src/p.py\n@@ -1,30 +1,30 @@\n"
        + "\n".join(f"-old_line_{i} = {i}" for i in range(30))
        + "\n"
        + "\n".join(f"+new_line_{i} = {i}" for i in range(30))
        + "\n*** End Patch\n"
    )

    msgs = [
        {"role": "user", "content": "multi-harness edits"},
        _tu("n1", "NotebookEdit", {
            "notebook_path": "nb/analysis.ipynb",
            "cell_id": "cell-7",
            "cell_type": "code",
            "edit_mode": "replace",
            "new_source": big_a,
        }),
        _tr("n1", "ok"),
        _tu("r1", "replace_file_content", {
            "TargetFile": "/ws/src/rf.py",
            "StartLine": 1,
            "EndLine": 30,
            "AllowMultiple": False,
            "TargetContent": big_a,
            "ReplacementContent": big_b,
            "Description": "update rf",
            "Instruction": "update rf",
        }),
        _tr("r1", "ok"),
        _tu("w1", "write_to_file", {
            "TargetFile": "/ws/src/wf.py",
            "CodeContent": big_a,
            "Overwrite": True,
            "Description": "create wf",
        }),
        _tr("w1", "ok"),
        _tu("p1", "apply_patch", {"input": big_patch}),
        _tr("p1", "ok"),
        _tu("c1", "ctx_edit", {
            "op": "replace",
            "ref": "repo:src/ce.py",
            "span": "1:30@abcd",
            "replacement": big_a,
            "apply": True,
        }),
        _tr("c1", "ok"),
        _tu("c2", "ctx_edit", {
            "op": "plan",
            "request": {
                "schema": "ctx.edit-request/v1",
                "edits": [{"path": "src/ce2.py", "span": "1:30@ef01", "replacement": big_a}],
            },
        }),
        _tr("c2", "ok"),
        # Recent tail
        _tu("t1", "Bash", {"command": "echo done"}),
        _tr("t1", "done"),
    ]

    out, stats = compact_transcript_edits(msgs, tmp_path, keep_recent=1, min_block_bytes=512)
    assert stats["tool_uses_elided"] == 6

    # NotebookEdit
    nb = out[1]["content"][0]["input"]
    assert nb["notebook_path"] == "nb/analysis.ipynb" and nb["cell_id"] == "cell-7"
    assert isinstance(nb["new_source"], str) and "[ctx rescue:" in nb["new_source"]

    # replace_file_content
    rf = out[3]["content"][0]["input"]
    assert rf["TargetFile"] == "/ws/src/rf.py" and rf["AllowMultiple"] is False
    assert rf["StartLine"] == 1 and rf["EndLine"] == 30
    assert "+1/-1 lines" in rf["ReplacementContent"]

    # write_to_file
    wf = out[5]["content"][0]["input"]
    assert wf["TargetFile"] == "/ws/src/wf.py" and wf["Overwrite"] is True
    assert "[ctx rescue:" in wf["CodeContent"]

    # apply_patch
    ap = out[7]["content"][0]["input"]
    assert isinstance(ap["input"], str) and "+30/-30 lines" in ap["input"]

    # ctx_edit replace (strict additionalProperties: False -> no extra keys!)
    ce1 = out[9]["content"][0]["input"]
    assert set(ce1.keys()) == {"op", "ref", "span", "replacement", "apply"}
    assert ce1["apply"] is True and "[ctx rescue:" in ce1["replacement"]

    # ctx_edit plan
    ce2 = out[11]["content"][0]["input"]
    assert set(ce2.keys()) == {"op", "request"}
    assert ce2["request"]["edits"][0]["path"] == "src/ce2.py"
    assert "[ctx rescue:" in ce2["request"]["edits"][0]["replacement"]


# ------------------------------------------------- resolved failed edit pairs
def test_resolved_failed_edit_pair_elided_while_unresolved_preserved(tmp_path):
    from ctx.rescue import compact_transcript_edits

    msgs = [
        {"role": "user", "content": "fix parser"},
        # Failed edit to src/parser.py -> WILL be resolved by u2
        _tu("u1", "Edit", {
            "file_path": "src/parser.py",
            "old_string": "def wrong_target():\n    return 1\n",
            "new_string": "def wrong_target():\n    return 2\n",
        }),
        _tr("u1", "Error: old_string not found in src/parser.py", is_error=True),
        # Successful edit to src/parser.py -> resolves u1!
        _tu("u2", "Edit", {
            "file_path": "src/parser.py",
            "old_string": "def real_target():\n    return 1\n",
            "new_string": "def real_target():\n    return 2\n",
        }),
        _tr("u2", "Successfully edited src/parser.py"),
        # Unresolved failed edit to src/lexer.py -> NO later successful edit to lexer.py!
        _tu("u3", "Edit", {
            "file_path": "src/lexer.py",
            "old_string": "def missing_lex():\n    pass\n",
            "new_string": "def missing_lex():\n    return 0\n",
        }),
        _tr("u3", "Error: old_string not found in src/lexer.py", is_error=True),
    ]

    out, stats = compact_transcript_edits(msgs, tmp_path, keep_recent=6, min_block_bytes=1024)
    assert stats["failed_edits_elided"] == 1

    # Resolved failed pair (u1): BOTH tool_use AND is_error tool_result elided!
    u1_in = out[1]["content"][0]["input"]
    u1_res = out[2]["content"][0]
    assert u1_in["file_path"] == "src/parser.py"
    assert "resolved failed Edit to parser.py" in u1_in["new_string"]
    assert u1_res["is_error"] is True
    assert "resolved failed Edit to parser.py" in u1_res["content"]

    # Successful recent edit (u2) untouched
    assert out[3]["content"][0]["input"] == msgs[3]["content"][0]["input"]
    assert out[4]["content"][0]["content"] == "Successfully edited src/parser.py"

    # Unresolved failed edit (u3) untouched!
    assert out[5]["content"][0]["input"] == msgs[5]["content"][0]["input"]
    assert out[6]["content"][0]["content"] == "Error: old_string not found in src/lexer.py"


# ----------------------- epoch latching, prefix stability & legacy rescue.json
def test_rescue_state_prefix_stability_across_growth_and_epochs(tmp_path):
    """THE Prompt-Cache Law: once an epoch freezes (_elide_ids, _elide_tool_use_ids),
    growing the transcript (even with new edits to previously read files!)
    MUST produce a byte-identical prefix until the next epoch, and already-
    frozen blocks NEVER mutate even when a later epoch opens."""
    from ctx.rescue import RescueState

    big_read_a = "# file a\n" + ("a = 1\n" * 200)
    big_read_b = "# file b\n" + ("b = 1\n" * 200)
    big_old = _code_block("svc", 35)
    big_new = big_old.replace("return x + 3", "return x + 333")

    t1 = [
        {"role": "user", "content": "work on a and b"},
        _tu("u0", "Read", {"file_path": "src/a.py"}),
        _tr("u0", big_read_a),
        _tu("u1", "Edit", {"file_path": "src/a.py", "old_string": big_old, "new_string": big_new}),
        _tr("u1", "ok"),
        _tu("u2", "Read", {"file_path": "src/b.py"}),
        _tr("u2", big_read_b),
        _tu("u3", "Bash", {"command": "pytest"}),
        _tr("u3", "x" * 1500),
    ]

    rs = RescueState(tmp_path, threshold_pct=70.0, keep_recent=1, min_block_bytes=1024)
    raw1 = json.dumps({"messages": t1}).encode("utf-8")
    out1_bytes, n1 = rs.maybe_rescue(raw1, window_pct=75.0)
    assert n1 > 0
    out1 = json.loads(out1_bytes)["messages"]

    # Verify rescue.json includes epochs and the frozen block ids
    saved = json.loads((tmp_path / "rescue.json").read_text(encoding="utf-8"))
    assert saved["epochs"] == 1
    assert saved["elide_ids"].get("u0") == 1  # Read a.py, superseded by the edit
    assert saved["elide_tool_use_ids"].get("u1") == 1  # the bulky Edit payload
    # Note: u2 (Read b.py) was frozen at Epoch 1 BEFORE b.py was edited!
    assert saved["elide_ids"].get("u2") == 1
    assert "superseded by later edit to b.py" not in out1[6]["content"][0]["content"]

    # Grow transcript with a NEW edit to b.py + new Read of c.py (pressure below threshold)
    t2 = t1 + [
        _tu("u4", "Edit", {"file_path": "src/b.py", "old_string": big_old, "new_string": big_new}),
        _tr("u4", "ok"),
        _tu("u5", "Read", {"file_path": "src/c.py"}),
        _tr("u5", "c = 1\n" * 200),
    ]
    raw2 = json.dumps({"messages": t2}).encode("utf-8")
    out2_bytes, n2 = rs.maybe_rescue(raw2, window_pct=30.0)
    assert n2 == n1
    out2 = json.loads(out2_bytes)["messages"]
    # STRICT PREFIX STABILITY: byte-identical prefix!
    assert json.dumps(out2[: len(out1)]) == json.dumps(out1)

    # Second epoch opens on t2: previously frozen u2 (Read b.py) MUST NOT mutate!
    out3_bytes, n3 = rs.maybe_rescue(raw2, window_pct=80.0)
    assert n3 > n1
    out3 = json.loads(out3_bytes)["messages"]
    assert json.dumps(out3[6]) == json.dumps(out1[6])  # frozen Read b.py immutable!
    assert json.dumps(out3[:7]) == json.dumps(out1[:7])  # entire Epoch 1 frozen prefix immutable!

    # Restart RescueState from disk: reproduces byte-identical output!
    rs.close()  # the old writer exits before the restarted one takes rescue.lock
    rs_restarted = RescueState(tmp_path, threshold_pct=70.0, keep_recent=1, min_block_bytes=1024)
    out4_bytes, n4 = rs_restarted.maybe_rescue(raw2, window_pct=10.0)
    assert n4 == n3
    assert json.loads(out4_bytes) == json.loads(out3_bytes)


def test_rescue_state_ignores_legacy_position_sets_and_says_so(tmp_path, capsys):
    """An older ctx froze blocks by position, which is not unique to a
    conversation: those sets are not reapplied (the client still holds every
    original block), the reason is named, and new epochs freeze by id."""
    from ctx.rescue import RescueState

    (tmp_path / "rescue.json").write_text(
        json.dumps({"epochs": 2, "elide": [0], "result_notes": {"0": "superseded_read:x.py"}}),
        encoding="utf-8",
    )
    msgs = [
        {"role": "user", "content": "hi"},
        _tu("u0", "Bash", {"command": "cat big"}),
        _tr("u0", "data-" + "z" * 1500),
        _tu("u1", "Bash", {"command": "echo ok"}),
        _tr("u1", "ok"),
    ]
    body = json.dumps({"messages": msgs}).encode()
    rs = RescueState(tmp_path, threshold_pct=70.0, keep_recent=1, min_block_bytes=1024)
    assert rs.degraded_reason == "rescue_state_legacy_ordinals_ignored"
    assert "rescue_state_legacy_ordinals_ignored" in capsys.readouterr().err
    out_bytes, n = rs.maybe_rescue(body, window_pct=10.0)
    assert n == 0 and out_bytes == body  # position 0 is not stubbed any more
    out_bytes, n = rs.maybe_rescue(body, window_pct=80.0)
    assert n == 1 and set(rs._elide_ids) == {"u0"} and rs._epochs == 3
    out = json.loads(out_bytes)["messages"]
    assert "ctx rescue: tool_result elided" in out[2]["content"][0]["content"]
    assert "superseded" not in out[2]["content"][0]["content"]  # the legacy note is not reused
    saved = json.loads((tmp_path / "rescue.json").read_text(encoding="utf-8"))
    assert "elide" not in saved and "result_notes" not in saved


def test_private_state_dir_never_leaks_host_path_in_tool_use_or_superseded_stubs(tmp_path, monkeypatch):
    from ctx.rescue import compact_transcript_edits

    monkeypatch.setenv("CTX_PRIVATE_LEDGERS_ALL", "1")
    secret_state = tmp_path / "secret-host-dir" / "ledgers" / "proxy"
    big = _code_block("priv", 30)
    msgs = [
        {"role": "user", "content": "edit"},
        _tu("u1", "Read", {"file_path": "src/a.py"}),
        _tr("u1", "k = 1\n" * 120),
        _tu("u2", "Write", {"file_path": "src/a.py", "content": big}),
        _tr("u2", "ok"),
        _tu("u3", "Bash", {"command": "pytest"}),
        _tr("u3", "ok"),
    ]
    out, stats = compact_transcript_edits(msgs, secret_state, keep_recent=1, min_block_bytes=512)
    assert stats["blocks_elided"] == 2
    serialized = json.dumps(out)
    assert str(tmp_path) not in serialized
    assert "secret-host-dir" not in serialized
    assert "private rescue archive" in out[2]["content"][0]["content"]
    assert "private rescue archive" in out[3]["content"][0]["input"]["content"]


def test_compact_transcript_edits_is_idempotent_and_measures_real_savings(tmp_path):
    from ctx.rescue import compact_transcript_edits
    from ctx.textutil import estimate_tokens

    file_v0 = "# app.py\n" + _code_block("app", 80)
    bad_old = _code_block("wrong", 35)
    bad_new = bad_old.replace("return x + 1", "return x + 999")
    good_old = _code_block("app", 40)
    good_new = good_old.replace("return x + 4", "return x * 4")
    new_helper = "# helper.py\n" + _code_block("helper", 60)

    msgs = [
        {"role": "user", "content": "refactor app.py and add helper.py"},
        _tu("t1", "Read", {"file_path": "src/app.py"}),
        _tr("t1", file_v0),
        # Failed edit retry
        _tu("t2", "Edit", {"file_path": "src/app.py", "old_string": bad_old, "new_string": bad_new}),
        _tr("t2", "Error: old_string not found in src/app.py\n" + bad_old, is_error=True),
        # Successful edit
        _tu("t3", "Edit", {"file_path": "src/app.py", "old_string": good_old, "new_string": good_new}),
        _tr("t3", "Edited src/app.py"),
        # Bulk write
        _tu("t4", "Write", {"file_path": "src/helper.py", "content": new_helper}),
        _tr("t4", "Wrote src/helper.py"),
        # Second edit to helper.py (supersedes Write!)
        _tu("t5", "Edit", {
            "file_path": "src/helper.py",
            "old_string": "return x + 0",
            "new_string": "return x + 1000",
        }),
        _tr("t5", "Edited src/helper.py"),
        # Recent test run (kept)
        _tu("t6", "Bash", {"command": "pytest -q"}),
        _tr("t6", "42 passed in 0.4s"),
    ]

    before_text = json.dumps(msgs, ensure_ascii=False)
    out1, stats1 = compact_transcript_edits(msgs, tmp_path, keep_recent=2, min_block_bytes=1024)
    after_text = json.dumps(out1, ensure_ascii=False)

    assert stats1["superseded_reads_elided"] == 1
    assert stats1["failed_edits_elided"] == 1
    assert stats1["tool_uses_elided"] >= 3
    assert stats1["bytes_saved"] == len(before_text.encode()) - len(after_text.encode())
    tok_before = estimate_tokens(len(before_text.encode("utf-8")))
    tok_after = estimate_tokens(len(after_text.encode("utf-8")))
    assert tok_after < tok_before * 0.4  # >60% token reduction on edit-heavy transcript!

    # Deterministic on re-run of original
    out_repeat, stats_repeat = compact_transcript_edits(msgs, tmp_path, keep_recent=2, min_block_bytes=1024)
    assert json.dumps(out_repeat, ensure_ascii=False) == after_text
    assert stats_repeat == stats1

    # Pure helper never writes rescue.json
    assert not (tmp_path / "rescue.json").exists()

    # Idempotent when run on already-compacted transcript!
    out2, stats2 = compact_transcript_edits(out1, tmp_path, keep_recent=2, min_block_bytes=1024)
    assert stats2["blocks_elided"] == 0
    assert json.dumps(out2, ensure_ascii=False) == after_text


def test_workspace_relative_elided_json_path_resolves_from_cwd(tmp_path):
    from ctx.rescue import compact_transcript_edits

    state = tmp_path / ".ctx-session-reads" / "proxy"
    big = _code_block("wsrel", 35)
    write_inp = {"file_path": "src/wsrel.py", "content": big}
    msgs = [
        {"role": "user", "content": "write"},
        _tu("w1", "Write", write_inp),
        _tr("w1", "ok"),
        _tu("b1", "Bash", {"command": "pytest"}),
        _tr("b1", "ok"),
    ]
    out, stats = compact_transcript_edits(msgs, state, keep_recent=1, min_block_bytes=512)
    assert stats["tool_uses_elided"] == 1
    stub = out[1]["content"][0]["input"]["content"]
    assert ".ctx-session-reads/proxy/elided/" in stub
    rel = stub.split("preserved verbatim at ")[1].rstrip("]")
    assert (tmp_path / rel).is_file()
    assert json.loads((tmp_path / rel).read_text(encoding="utf-8")) == write_inp


def test_edit_insert_delete_and_diff_preview_hard_cap(tmp_path):
    from ctx.rescue import DIFF_PREVIEW_MAX_CHARS, compact_transcript_edits

    huge_old = _code_block("huge_old", 80)
    huge_new = _code_block("huge_new", 80)
    msgs = [
        {"role": "user", "content": "edits"},
        # 1. Pure insertion (old_string == "")
        _tu("e1", "Edit", {"file_path": "src/a.py", "old_string": "", "new_string": huge_new}),
        _tr("e1", "ok"),
        # 2. Pure deletion (new_string == "")
        _tu("e2", "Edit", {"file_path": "src/b.py", "old_string": huge_old, "new_string": ""}),
        _tr("e2", "ok"),
        # 3. Massive replacement (every line changed -> preview MUST stay <= 320 chars)
        _tu("e3", "Edit", {"file_path": "src/c.py", "old_string": huge_old, "new_string": huge_new}),
        _tr("e3", "ok"),
        # Recent tail
        _tu("t1", "Bash", {"command": "ok"}),
        _tr("t1", "ok"),
    ]
    out, stats = compact_transcript_edits(msgs, tmp_path, keep_recent=1, min_block_bytes=512)
    assert stats["tool_uses_elided"] == 3

    # Pure insertion keeps old_string == ""
    in1 = out[1]["content"][0]["input"]
    assert in1["old_string"] == ""
    assert "+80/-0 lines" in in1["new_string"]
    assert len(in1["new_string"].partition("\n")[2]) <= DIFF_PREVIEW_MAX_CHARS

    # Pure deletion keeps new_string == ""
    in2 = out[3]["content"][0]["input"]
    assert in2["new_string"] == ""
    assert "+0/-80 lines" in in2["old_string"]
    assert len(in2["old_string"].partition("\n")[2]) <= DIFF_PREVIEW_MAX_CHARS

    # Massive replacement caps preview strictly at <= 320 chars
    in3 = out[5]["content"][0]["input"]
    assert "+80/-80 lines" in in3["new_string"]
    preview3 = in3["new_string"].partition("\n")[2]
    assert 0 < len(preview3) <= DIFF_PREVIEW_MAX_CHARS


def test_str_replace_editor_create_insert_and_multi_replace_file_content(tmp_path):
    from ctx.rescue import compact_transcript_edits

    big_a = _code_block("sre", 30)
    big_b = big_a.replace("return x + 3  # padding line 3", "return x * 3  # padding line 3")
    msgs = [
        {"role": "user", "content": "various edit tools"},
        _tu("s1", "str_replace_editor", {
            "command": "create",
            "path": "src/new.py",
            "file_text": big_a,
        }),
        _tr("s1", "created"),
        _tu("s2", "str_replace_editor", {
            "command": "insert",
            "path": "src/new.py",
            "insert_line": 5,
            "new_str": big_a,
        }),
        _tr("s2", "inserted"),
        _tu("m1", "multi_replace_file_content", {
            "TargetFile": "/ws/src/mr.py",
            "ReplacementChunks": [
                {
                    "StartLine": 1,
                    "EndLine": 30,
                    "AllowMultiple": False,
                    "TargetContent": big_a,
                    "ReplacementContent": big_b,
                },
                {
                    "StartLine": 40,
                    "EndLine": 40,
                    "AllowMultiple": False,
                    "TargetContent": "z = 1",
                    "ReplacementContent": "z = 2",
                },
            ],
        }),
        _tr("m1", "ok"),
        _tu("b1", "Bash", {"command": "pytest"}),
        _tr("b1", "ok"),
    ]
    out, stats = compact_transcript_edits(msgs, tmp_path, keep_recent=1, min_block_bytes=512)
    assert stats["tool_uses_elided"] == 3
    assert "[ctx rescue:" in out[1]["content"][0]["input"]["file_text"]
    assert out[1]["content"][0]["input"]["command"] == "create"
    assert "[ctx rescue:" in out[3]["content"][0]["input"]["new_str"]
    assert out[3]["content"][0]["input"]["insert_line"] == 5
    mr = out[5]["content"][0]["input"]
    assert mr["TargetFile"] == "/ws/src/mr.py"
    assert "+1/-1 lines" in mr["ReplacementChunks"][0]["ReplacementContent"]
    assert mr["ReplacementChunks"][1]["TargetContent"] == "z = 1"


def test_multifile_failed_patch_requires_all_files_resolved(tmp_path):
    from ctx.rescue import compact_transcript_edits

    two_file_patch = (
        "*** Begin Patch\n"
        "*** Update File: src/a.py\n@@ -1 +1 @@\n-a=1\n+a=2\n"
        "*** Update File: src/b.py\n@@ -1 +1 @@\n-b=1\n+b=2\n"
        "*** End Patch\n"
    )
    # Only src/a.py gets a later successful edit; src/b.py does NOT -> still unresolved!
    msgs_partial = [
        {"role": "user", "content": "patch two files"},
        _tu("p1", "apply_patch", {"input": two_file_patch}),
        _tr("p1", "Error: hunk failed on src/b.py", is_error=True),
        _tu("e1", "Edit", {"file_path": "src/a.py", "old_string": "a=1", "new_string": "a=2"}),
        _tr("e1", "ok"),
    ]
    out_partial, stats_partial = compact_transcript_edits(
        msgs_partial, tmp_path / "p1", keep_recent=6, min_block_bytes=1024
    )
    assert stats_partial["failed_edits_elided"] == 0
    assert out_partial[2]["content"][0]["content"] == "Error: hunk failed on src/b.py"

    # Now src/b.py ALSO gets a later successful edit -> resolved!
    msgs_resolved = msgs_partial + [
        _tu("e2", "Edit", {"file_path": "src/b.py", "old_string": "b=1", "new_string": "b=2"}),
        _tr("e2", "ok"),
    ]
    out_resolved, stats_resolved = compact_transcript_edits(
        msgs_resolved, tmp_path / "p2", keep_recent=6, min_block_bytes=1024
    )
    assert stats_resolved["failed_edits_elided"] == 1
    assert "resolved failed apply_patch" in out_resolved[1]["content"][0]["input"]["input"]
    assert "resolved failed apply_patch" in out_resolved[2]["content"][0]["content"]


def test_apply_elision_direct_prefix_stability_with_elide_tool_use(tmp_path):
    from ctx.rescue import apply_elision

    big_old = _code_block("pref", 30)
    big_new = big_old.replace("return x + 1  # padding line 1", "return x + 99  # padding line 1")
    t1 = [
        {"role": "user", "content": "task"},
        _tu("u0", "Read", {"file_path": "src/x.py"}),
        _tr("u0", "x = 1\n" * 200),
        _tu("u1", "Edit", {"file_path": "src/x.py", "old_string": big_old, "new_string": big_new}),
        _tr("u1", "ok"),
    ]
    t2 = t1 + [
        _tu("u2", "Edit", {"file_path": "src/x.py", "old_string": "a", "new_string": "b"}),
        _tr("u2", "ok"),
    ]
    notes = {0: "superseded_edit:x.py"}
    out1, n1 = apply_elision(t1, {0}, tmp_path, elide_tool_use={1}, result_notes=notes)
    out2, n2 = apply_elision(t2, {0}, tmp_path, elide_tool_use={1}, result_notes=notes)
    assert n1 == n2 == 2
    assert json.dumps(out2[: len(out1)]) == json.dumps(out1)


def _frozen_edits_session() -> tuple[list[dict], set[str], dict[str, str]]:
    """Frozen edits of each compaction shape, one with a note, one that
    compacts to nothing smaller, one sent with a stub in it already."""
    big_old = _code_block("memo", 30)
    big_new = big_old.replace("return x + 4", "return x * 4")
    msgs = [
        {"role": "user", "content": "task"},
        _tu("e1", "Edit", {"file_path": "src/a.py", "old_string": big_old, "new_string": big_new}),
        _tr("e1", "ok"),
        _tu("w1", "Write", {"file_path": "src/b.py", "content": _code_block("w", 40)}),
        _tr("w1", "ok"),
        _tu("m1", "MultiEdit", {"file_path": "src/c.py", "edits": [
            {"old_string": _code_block("ma", 15), "new_string": _code_block("mb", 15)},
            {"old_string": "k = 1", "new_string": "k = 2"},
        ]}),
        _tr("m1", "ok"),
        _tu("f1", "Edit", {"file_path": "src/d.py", "old_string": big_old, "new_string": big_new}),
        _tr("f1", "error: old_string not found", is_error=True),
        _tu("s1", "Edit", {"file_path": "src/e.py", "old_string": "x = 1", "new_string": "x = 2" * 30}),
        _tr("s1", "ok"),
    ]
    notes = {"w1": "superseded_write:b.py", "f1": "resolved_failed:d.py"}
    return msgs, {"e1", "w1", "m1", "f1", "s1"}, notes


def test_apply_elision_compacts_each_frozen_edit_once_and_sends_the_same_bytes(tmp_path, monkeypatch):
    """The memo of each frozen edit's compaction changes no byte of the
    output, as the transcript grows, an edit's note changes, a client sends
    its keys in another order, or a caller changes what it was given."""
    import ctx.rescue as R

    calls: list[str] = []
    compact = R._compact_edit_input

    def counted(name, orig_input, *a, **kw):
        calls.append(name)
        return compact(name, orig_input, *a, **kw)

    monkeypatch.setattr(R, "_compact_edit_input", counted)
    msgs, ids, notes = _frozen_edits_session()
    memo: dict = {}

    def both(messages, notes_by_id):
        s_memo: dict = {}
        s_plain: dict = {}
        got = R.apply_elision(
            json.loads(json.dumps(messages)), set(), tmp_path, elide_tool_use_ids=ids,
            tool_use_notes_by_id=notes_by_id, stats=s_memo, compacted=memo,
        )
        n_calls = len(calls)
        want = R.apply_elision(
            json.loads(json.dumps(messages)), set(), tmp_path, elide_tool_use_ids=ids,
            tool_use_notes_by_id=notes_by_id, stats=s_plain,
        )
        del calls[n_calls:]
        assert json.dumps(got[0]) == json.dumps(want[0])
        assert got[1] == want[1] and s_memo == s_plain
        return got

    out, n = both(msgs, notes)
    assert n == 4 and len(calls) == 5  # s1's stub is no smaller: sent verbatim
    assert out[9]["content"][0] == msgs[9]["content"][0]
    for k in range(3):
        msgs = msgs + [_tu(f"b{k}", "Bash", {"command": "pytest -q"}), _tr(f"b{k}", "1 passed")]
        out, _ = both(msgs, notes)
        out[1]["content"][0]["input"]["old_string"] = "a caller's own change"
    assert len(calls) == 5  # diffed and redacted once, for every request since
    assert len(memo) == 5

    both(msgs, {**notes, "e1": "superseded_edit:a.py"})
    assert calls == ["Edit", "Write", "MultiEdit", "Edit", "Edit", "Edit"]

    edit = msgs[1]["content"][0]["input"]
    msgs[1]["content"][0]["input"] = dict(reversed(list(edit.items())))
    out, _ = both(msgs, notes)
    assert list(out[1]["content"][0]["input"]) == ["new_string", "old_string", "file_path"]
    assert len(calls) == 7
    out, _ = both(msgs, notes)
    assert len(calls) == 7
    msgs[1]["content"][0]["input"]["new_string"] += "\n# resent with more"
    both(msgs, notes)
    assert len(calls) == 8
    entry = msgs[5]["content"][0]["input"]["edits"][0]
    msgs[5]["content"][0]["input"]["edits"][0] = dict(reversed(list(entry.items())))
    out, _ = both(msgs, notes)
    assert list(out[5]["content"][0]["input"]["edits"][0]) == ["new_string", "old_string"]
    assert calls[8:] == ["MultiEdit"]


def test_apply_elisions_memo_follows_each_edits_archive_handle(tmp_path):
    """A frozen edit archived in the store is sent with its ``blob:``
    handle, one archived only as a file with its path: the memo, kept
    across both, gives each request what it would compute itself."""
    from ctx.rescue import apply_elision
    from ctx.store import Store

    msgs, ids, notes = _frozen_edits_session()
    memo: dict = {}
    store = Store("ws_rescue_memo_test", state_root=tmp_path / "store")
    try:
        sent = []
        for s in (None, store, None, store):
            kw = {"elide_tool_use_ids": ids, "tool_use_notes_by_id": notes, "store": s}
            got, n = apply_elision(json.loads(json.dumps(msgs)), set(), tmp_path / "state", compacted=memo, **kw)
            want, m = apply_elision(json.loads(json.dumps(msgs)), set(), tmp_path / "state", **kw)
            assert json.dumps(got) == json.dumps(want) and n == m
            sent.append(json.dumps(got[1]))
        assert sent[0] == sent[2] != sent[1] == sent[3]
        assert "blob:" in sent[1] and "blob:" not in sent[0]
    finally:
        store.close()


def _nested(depth: int) -> list:
    value: list = []
    for _ in range(depth):
        value = [value]
    return value


def test_a_deeply_nested_edit_input_keeps_every_stub_sent(tmp_path):
    """An edit whose input nests 600 deep (deeper than Python code may
    recurse, not deeper than the request's JSON parse goes) is compacted as
    any other, with or without the memo, and freezing it takes back no stub
    already sent."""
    import ctx.rescue as R

    big = "".join(f"    x{j} = compute({j})\n" for j in range(60))
    base = [
        {"role": "user", "content": "work"},
        _tu("u0", "Read", {"file_path": "src/a.py"}),
        _tr("u0", "# a\n" + "a = 1\n" * 300),
        _tu("u1", "Bash", {"command": "pytest"}),
        _tr("u1", "x" * 1500),
        _tu("u2", "Bash", {"command": "ls"}),
        _tr("u2", "ok"),
    ]
    later = [
        _tu("e1", "Edit", {"file_path": "src/b.py", "old_string": big,
                           "new_string": big.replace("(1", "(9"), "meta": _nested(600)}),
        _tr("e1", "ok"),
        _tu("u3", "Bash", {"command": "pytest -x"}),
        _tr("u3", "y" * 1500),
        _tu("u4", "Bash", {"command": "ls"}),
        _tr("u4", "ok"),
    ]
    rs = R.RescueState(tmp_path / "state", threshold_pct=70.0, keep_recent=1, min_block_bytes=1024)
    try:
        sent = []
        for msgs, pct in [(base, 75.0), (base + later[:2], 30.0), (base + later, 75.0), (base + later, 30.0)]:
            out, n = rs.maybe_rescue(json.dumps({"messages": msgs}).encode(), window_pct=pct)
            sent.append((n, json.loads(out)["messages"]))
        assert all(R._is_rescue_stub(m[2]["content"][0]["content"]) for _n, m in sent)
        assert "e1" in rs._elide_tool_use_ids and rs._compacted
        n3, m3 = sent[2]
        assert n3 > sent[0][0] and sent[3][0] == n3
        assert m3[7]["content"][0]["input"]["old_string"] != big
        assert m3[7]["content"][0]["input"]["meta"] == _nested(600)
        assert json.dumps(sent[3][1][:8]) == json.dumps(m3[:8])
    finally:
        rs.close()
    msgs = base + later
    ids = {"e1"}
    memo: dict = {}
    want = R.apply_elision(msgs, set(), tmp_path / "plain", elide_tool_use_ids=ids)
    for _ in range(2):
        got = R.apply_elision(msgs, set(), tmp_path / "plain", elide_tool_use_ids=ids, compacted=memo)
        assert json.dumps(got[0]) == json.dumps(want[0]) and got[1] == want[1] == 1


def test_apply_elisions_compaction_memo_keeps_only_frozen_ids(tmp_path):
    """The memo is held to about twice the frozen edits: an id no longer
    frozen (its conversation done, the proxy's state reset) is dropped."""
    from ctx.rescue import apply_elision

    big_old = _code_block("bound", 20)
    msgs = [{"role": "user", "content": "task"}]
    for i in range(120):
        new = big_old.replace("return x + 3", f"return x * {i}")
        msgs += [
            _tu(f"e{i}", "Edit", {"file_path": f"src/f{i}.py", "old_string": big_old, "new_string": new}),
            _tr(f"e{i}", "ok"),
        ]
    memo: dict = {}
    for i in range(0, 120, 2):
        apply_elision(msgs, set(), tmp_path, elide_tool_use_ids={f"e{i}", f"e{i + 1}"}, compacted=memo)
        assert len(memo) <= 2 * 2 + 64
    assert {k[0] for k in memo} >= {"e118", "e119"}
    apply_elision(msgs, set(), tmp_path, elide_tool_use_ids={f"e{i}" for i in range(120)}, compacted=memo)
    assert len(memo) == 120
    apply_elision(msgs, set(), tmp_path, elide_tool_use_ids={f"e{i}" for i in range(120)}, compacted=memo)
    assert len(memo) == 120
    kept = {k: v for k, v in memo.items() if k[0] in {f"e{i}" for i in range(10)}}
    apply_elision(msgs, set(), tmp_path, elide_tool_use_ids={f"e{i}" for i in range(10)}, compacted=memo)
    assert memo.keys() == kept.keys() and all(memo[k] is v for k, v in kept.items())


def test_rescue_state_compacts_a_frozen_edit_once_across_requests(tmp_path, monkeypatch):
    import ctx.rescue as R

    calls: list[str] = []
    compact = R._compact_edit_input

    def counted(name, orig_input, *a, **kw):
        calls.append(name)
        return compact(name, orig_input, *a, **kw)

    monkeypatch.setattr(R, "_compact_edit_input", counted)
    big_old = _code_block("svc", 35)
    msgs = [
        {"role": "user", "content": "work on a"},
        _tu("u0", "Read", {"file_path": "src/a.py"}),
        _tr("u0", "# file a\n" + ("a = 1\n" * 200)),
        _tu("u1", "Edit", {"file_path": "src/a.py", "old_string": big_old,
                           "new_string": big_old.replace("return x + 3", "return x + 333")}),
        _tr("u1", "ok"),
        _tu("u3", "Bash", {"command": "pytest"}),
        _tr("u3", "x" * 1500),
    ]
    rs = R.RescueState(tmp_path, threshold_pct=70.0, keep_recent=1, min_block_bytes=1024)
    try:
        out1, n1 = rs.maybe_rescue(json.dumps({"messages": msgs}).encode(), window_pct=75.0)
        assert n1 > 0 and "u1" in rs._elide_tool_use_ids
        first = len(calls)
        for k in range(3):
            msgs = msgs + [_tu(f"b{k}", "Bash", {"command": "ls"}), _tr(f"b{k}", "ok")]
            out, n = rs.maybe_rescue(json.dumps({"messages": msgs}).encode(), window_pct=30.0)
            assert n == n1
            assert json.loads(out)["messages"][:7] == json.loads(out1)["messages"][:7]
        assert len(calls) == first
    finally:
        rs.close()


# ------------------------------------------------ checkpoint.py edit_diffs
def test_checkpoint_edit_diffs_pins_diff_blobs_against_gc_and_renders_concisely(tmp_path, monkeypatch):
    from ctx import capsule
    from ctx.checkpoint import create_checkpoint, render_checkpoint, show_checkpoint
    from ctx.refs import RefError
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    ws = resolve_workspace(str(repo))
    store = Store(ws.workspace_id, workspace_root=ws.root)
    try:
        diff1_bytes = b"--- a/src/rescue.py\n+++ b/src/rescue.py\n@@ -1 +1 @@\n-old\n+new\n"
        diff2_bytes = b"--- a/src/checkpoint.py\n+++ b/src/checkpoint.py\n@@ -1 +1 @@\n-a\n+b\n"
        unpinned_bytes = b"ephemeral unpinned blob\n"
        b1 = store.put_blob(diff1_bytes)
        b2 = store.put_blob(diff2_bytes)
        b_dead = store.put_blob(unpinned_bytes)

        # Backdate object timestamps so gc(0, override_retention=True) collects unpinned blobs
        with store.db:
            store.db.execute("UPDATE objects SET created_at = created_at - 100000")

        cp_id, rendered = create_checkpoint(
            store,
            ws,
            goal="Ship Slice 4 edit compaction",
            state="implementation complete",
            decisions=["freeze tool_use ordinals per epoch"],
            edit_diffs=[
                {
                    "path": "src/rescue.py",
                    "diffRef": f"blob:{b1[:12].upper()}",  # uppercase short ref -> normalized!
                    "summary": "+120/-10 lines: add supersession planner",
                    "diagnosticDelta": "-2 errors, 0 warnings",
                },
                {
                    "path": "src/checkpoint.py",
                    "diffRef": f"blob:{b2[:12]}",
                    "summary": "+30/-2 lines: pin edit_diffs",
                    "diagnosticDelta": {"errors": 0, "warnings": -1},
                },
            ],
        )

        # Manifest stays ctx.checkpoint/v1 with normalized 12-char lowercase diffRefs
        manifest = store.get_manifest(cp_id)
        assert manifest["schema"] == "ctx.checkpoint/v1"
        assert len(manifest["editDiffs"]) == 2
        assert manifest["editDiffs"][0]["diffRef"] == f"blob:{b1[:12]}"
        assert manifest["editDiffs"][1]["diffRef"] == f"blob:{b2[:12]}"

        # Rendered concisely in both create_checkpoint and show_checkpoint
        assert "edit diffs (pinned):" in rendered
        assert f"src/rescue.py (blob:{b1[:12]})" in rendered
        assert "+120/-10 lines: add supersession planner" in rendered
        assert "-2 errors, 0 warnings" in rendered
        assert f"src/checkpoint.py (blob:{b2[:12]})" in rendered
        assert "errors=0, warnings=-1" in rendered
        assert show_checkpoint(store, ws, f"checkpoint:{cp_id[:12]}") == rendered

        # Aggressive GC collects unpinned blob, NEVER collects pinned diffRef blobs!
        from ctx.store import UnknownIdError

        gc_res = store.gc(0, override_retention=True)
        assert gc_res["blobs_removed"] >= 1
        assert store.get_blob(b1) == diff1_bytes
        assert store.get_blob(b2) == diff2_bytes
        with pytest.raises(UnknownIdError):
            store.get_blob(b_dead)

        # Capsule export traverses checkpoint editDiffs and bundles both diff blobs!
        cap_path = tmp_path / "cp_edits.ctxcap"
        report = capsule.export(store, [f"checkpoint:{cp_id[:12]}"], cap_path)
        assert report.blobs == 2
        _, cap_blobs, problems = capsule.verify(cap_path)
        assert not problems
        assert diff1_bytes in cap_blobs.values()
        assert diff2_bytes in cap_blobs.values()

        # Secrets in edit_diffs summary are redacted when rendered!
        secret_tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
        _, redacted_doc = create_checkpoint(
            store,
            ws,
            goal="redact test",
            edit_diffs=[{"path": "src/auth.py", "diffRef": f"blob:{b1[:12]}", "summary": f"token {secret_tok}"}],
        )
        assert secret_tok not in redacted_doc
        assert "[ctx:redacted:github-token:" in redacted_doc

        # Backward compatibility: checkpoint without edit_diffs omits editDiffs key
        cp_plain_id, plain_doc = create_checkpoint(store, ws, goal="plain checkpoint")
        plain_manifest = store.get_manifest(cp_plain_id)
        assert "editDiffs" not in plain_manifest
        assert "edit diffs (pinned):" not in plain_doc
        # Legacy manifest without editDiffs renders cleanly
        assert "goal: plain checkpoint" in render_checkpoint(ws, cp_plain_id, plain_manifest)

        # Validation: non-blob diffRef or missing path fails with RefError
        with pytest.raises(RefError):
            create_checkpoint(store, ws, goal="bad", edit_diffs=[{"path": "", "diffRef": f"blob:{b1[:12]}"}])
        with pytest.raises(RefError):
            create_checkpoint(store, ws, goal="bad", edit_diffs=[{"path": "a.py", "diffRef": "repo:a.py"}])
    finally:
        store.close()


# ----------------------- interrogate regressions: redaction & ctx_edit dry-run
def test_rescue_stubs_redact_interior_secrets_while_preserving_verbatim_on_disk(tmp_path):
    """Finding #2: interior secrets (ghp_, AKIA, sk-ant-, PEM keys) MUST NEVER
    appear unredacted in Edit diff previews, apply_patch previews, Write
    head/tail hints, MultiEdit/ctx_edit previews, or tool_result head_line
    stubs — while the raw verbatim bytes remain intact on disk before elision."""
    from ctx.rescue import compact_transcript_edits

    gh_tok = "ghp_" + "AbCdEf0123456789GhIjKlMnOpQr"
    aws_key = "AKIA" + "IOSFODNN7EXAMPLE"
    ant_key = "sk-ant-api03-" + "ZzYyXxWwVvUuTtSsRrQqPpOoNnMm"
    pem_secret_line = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC9"

    edit_old = f"TOKEN = '{gh_tok}'\n" + _code_block("sec", 25)
    edit_new = f"TOKEN = '{ant_key}'\n" + _code_block("sec", 25)
    # Also test tiny inline old_string (< 140B) carrying an interior secret
    tiny_old_secret = f"AWS = '{aws_key}'"
    tiny_new_big = f"AWS = '{ant_key}'\n" + _code_block("aws", 25)

    write_body = (
        f"# header secret {gh_tok}\n"
        + _code_block("wsec", 30)
        + f"\n# tail secret {aws_key}\n"
    )
    patch_body = (
        "*** Begin Patch\n*** Update File: src/cfg.py\n@@ -1,2 +1,2 @@\n"
        f"-KEY = '{gh_tok}'\n"
        f"+KEY = '{ant_key}'\n"
        + "\n".join(f"+padding_config_value_{i} = {i}  # extra padding" for i in range(25))
        + "\n*** End Patch\n"
    )
    pem_old = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        f"{pem_secret_line}\n"
        "-----END RSA PRIVATE KEY-----\n"
        + _code_block("pem", 20)
    )
    pem_new = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        f"{pem_secret_line}NEW\n"
        "-----END RSA PRIVATE KEY-----\n"
        + _code_block("pem", 20)
    )
    multi_old = f"SECRET = '{aws_key}'\n" + _code_block("msec", 15)
    multi_new = f"SECRET = '{gh_tok}'\n" + _code_block("msec", 15)
    ctx_rep = f"ANTHROPIC_KEY = '{ant_key}'\n" + _code_block("csec", 25)
    tr_body = f"ENV GITHUB_TOKEN={gh_tok} AWS={aws_key} ANT={ant_key}\n" + ("x" * 1500)

    msgs = [
        {"role": "user", "content": "rotate credentials"},
        _tu("b0", "Bash", {"command": "env"}),
        _tr("b0", tr_body),
        _tu("e1", "Edit", {"file_path": "src/a.py", "old_string": edit_old, "new_string": edit_new}),
        _tr("e1", "ok"),
        _tu("e2", "Edit", {"file_path": "src/b.py", "old_string": tiny_old_secret, "new_string": tiny_new_big}),
        _tr("e2", "ok"),
        _tu("w1", "Write", {"file_path": "src/c.py", "content": write_body}),
        _tr("w1", "ok"),
        _tu("p1", "apply_patch", {"input": patch_body}),
        _tr("p1", "ok"),
        _tu("e3", "Edit", {"file_path": "src/key.pem", "old_string": pem_old, "new_string": pem_new}),
        _tr("e3", "ok"),
        _tu("m1", "MultiEdit", {"file_path": "src/m.py", "edits": [{"old_string": multi_old, "new_string": multi_new}]}),
        _tr("m1", "ok"),
        _tu("c1", "ctx_edit", {"op": "replace", "ref": "repo:src/d.py", "span": "1:20@abcd", "replacement": ctx_rep, "apply": True}),
        _tr("c1", "ok"),
        # Recent tail (protected)
        _tu("tail", "Bash", {"command": "pytest -q"}),
        _tr("tail", "all green"),
    ]

    out, stats = compact_transcript_edits(msgs, tmp_path, keep_recent=1, min_block_bytes=512)
    assert stats["tool_results_elided"] >= 1
    assert stats["tool_uses_elided"] == 7

    wire = json.dumps(out)
    for leaked in (gh_tok, aws_key, ant_key, pem_secret_line):
        assert leaked not in wire, f"secret leaked into compacted stub: {leaked}"

    # Redaction markers appear in stubs across tool_result, Edit, Write, apply_patch, MultiEdit, ctx_edit
    assert "[ctx:redacted:" in out[2]["content"][0]["content"]
    assert "[ctx:redacted:" in out[3]["content"][0]["input"]["new_string"]
    assert "[ctx:redacted:" in out[5]["content"][0]["input"]["old_string"]
    assert "[ctx:redacted:" in out[7]["content"][0]["input"]["content"]
    assert "[ctx:redacted:" in out[9]["content"][0]["input"]["input"]
    assert "[ctx:redacted:" in out[13]["content"][0]["input"]["edits"][0]["new_string"]
    assert "[ctx:redacted:" in out[15]["content"][0]["input"]["replacement"]

    # Verbatim raw bytes MUST still be preserved on disk!
    txt_blobs = [p.read_text(encoding="utf-8") for p in (tmp_path / "elided").glob("*.txt")]
    json_blobs = [p.read_text(encoding="utf-8") for p in (tmp_path / "elided").glob("*.json")]
    assert tr_body in txt_blobs
    assert any(gh_tok in j and ant_key in j for j in json_blobs)
    assert any(pem_secret_line in j for j in json_blobs)


def test_ctx_edit_replace_dry_run_default_does_not_supersede_or_resolve(tmp_path):
    """Finding #3: ctx_edit(op='replace') defaults to apply=False (read-only
    preview). Omitting `apply` or passing `apply=False` MUST NOT supersede a
    prior Read or mark a prior failed Edit as resolved; only `apply=True` may."""
    from ctx.rescue import compact_transcript_edits

    read_body = "x = 1\n" * 120  # 720 B (>= 512 superseded threshold, < 1024 normal)
    failed_err = "Error: old_string not found in src/app.py"

    # 1. Dry-run ctx_edit(op="replace") omitting `apply` -> NOT mutating
    msgs_omitted = [
        {"role": "user", "content": "preview replace"},
        _tu("r1", "Read", {"file_path": "src/app.py"}),
        _tr("r1", read_body),
        _tu("f1", "Edit", {"file_path": "src/app.py", "old_string": "bad", "new_string": "good"}),
        _tr("f1", failed_err, is_error=True),
        _tu("c1", "ctx_edit", {
            "op": "replace",
            "ref": "repo:src/app.py",
            "span": "1:5@abcd",
            "replacement": "x = 2\n",
        }),
        _tr("c1", '{"outcome":"preview"}'),
    ]
    out_omit, stats_omit = compact_transcript_edits(
        msgs_omitted, tmp_path / "omit", keep_recent=10, min_block_bytes=1024
    )
    assert stats_omit["superseded_reads_elided"] == 0
    assert stats_omit["failed_edits_elided"] == 0
    assert out_omit[2]["content"][0]["content"] == read_body
    assert out_omit[4]["content"][0]["content"] == failed_err

    # 2. Explicit apply=False -> NOT mutating
    msgs_false = list(msgs_omitted)
    msgs_false[5] = _tu("c1", "ctx_edit", {
        "op": "replace",
        "ref": "repo:src/app.py",
        "span": "1:5@abcd",
        "replacement": "x = 2\n",
        "apply": False,
    })
    out_false, stats_false = compact_transcript_edits(
        msgs_false, tmp_path / "false", keep_recent=10, min_block_bytes=1024
    )
    assert stats_false["superseded_reads_elided"] == 0
    assert stats_false["failed_edits_elided"] == 0

    # 3. Explicit apply=True -> IS mutating: supersedes prior Read AND resolves failed Edit!
    msgs_true = list(msgs_omitted)
    msgs_true[5] = _tu("c1", "ctx_edit", {
        "op": "replace",
        "ref": "repo:src/app.py",
        "span": "1:5@abcd",
        "replacement": "x = 2\n",
        "apply": True,
    })
    out_true, stats_true = compact_transcript_edits(
        msgs_true, tmp_path / "true", keep_recent=10, min_block_bytes=1024
    )
    assert stats_true["superseded_reads_elided"] == 1
    assert stats_true["failed_edits_elided"] == 1
    assert "superseded by later edit to app.py" in out_true[2]["content"][0]["content"]
    assert "resolved failed Edit to app.py" in out_true[4]["content"][0]["content"]


