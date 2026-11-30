"""Tests for per-session read ledger and lossless diff-since-last-read projection."""

from __future__ import annotations

import hashlib
import json

from conftest import make_store, make_ws
from ctx import anchors
from ctx.read_delta import (
    MAX_LEDGER_ENTRIES,
    SessionReadLedger,
    maybe_diff_read,
)


def _make_large_python(n_lines: int = 160, prefix: str = "item") -> str:
    return "\n".join(
        f"{prefix}_{i:03d} = 'value_{i:03d}_padding_for_realistic_line_width'"
        for i in range(1, n_lines + 1)
    ) + "\n"


def test_record_read_merges_overlapping_and_adjacent_ranges(state_home, workspace_dir):
    ws = make_ws(workspace_dir)
    ledger = SessionReadLedger(ws.root, session_id="sess-merge", ws=ws)
    sha = hashlib.sha256(b"data").hexdigest()

    ledger.record_read("a.py", sha256=sha, blob_ref="blob:" + sha, total_lines=200, start_line=1, end_line=40)
    ledger.record_read("a.py", sha256=sha, blob_ref="blob:" + sha, total_lines=200, start_line=35, end_line=80)
    ledger.record_read("a.py", sha256=sha, blob_ref="blob:" + sha, total_lines=200, start_line=81, end_line=100)
    ledger.record_read("a.py", sha256=sha, blob_ref="blob:" + sha, total_lines=200, start_line=150, end_line=180)

    entry = ledger.get_entry("a.py")
    assert entry is not None
    assert entry["ranges"] == [[1, 100], [150, 180]]
    assert entry["editCountSinceRead"] == 0


def test_unchanged_large_reread_returns_lossless_pointer(state_home, workspace_dir):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    text = _make_large_python(120)
    assert len(text.encode("utf-8")) > 2048
    (workspace_dir / "big.py").write_text(text, encoding="utf-8")

    # First read: not seen yet -> returns None and records read.
    first = maybe_diff_read(
        store, ws, "big.py", current_text=text, start_line=1, end_line=120, session_id="s1"
    )
    assert first is None

    # Second identical read -> concise lossless unchanged pointer.
    second = maybe_diff_read(
        store, ws, "big.py", current_text=text, start_line=1, end_line=120, session_id="s1"
    )
    assert second is not None
    assert second.kind == "unchanged"
    assert second.saved_bytes > 2000
    assert second.rendered_bytes < second.raw_bytes
    expected_anchor = anchors.anchor(text.splitlines())
    assert f"L1:120@{expected_anchor}" in second.rendered
    assert "ctx get blob:" in second.rendered
    assert "--lines 1:120" in second.rendered
    assert str(workspace_dir) not in second.rendered
    assert "\x1b" not in second.rendered
    # Blob handle resolves losslessly to exact file bytes.
    assert store.get_blob(second.blob_ref.removeprefix("blob:")) == text.encode("utf-8")

    # Determinism: repeating produces byte-identical rendered output.
    third = maybe_diff_read(
        store, ws, "big.py", current_text=text, start_line=1, end_line=120, session_id="s1"
    )
    assert third is not None and third.rendered == second.rendered


def test_small_unchanged_reread_and_uncovered_extension_return_none(state_home, workspace_dir):
    ws = make_ws(workspace_dir)
    store = make_store(ws)

    # Small file (< 2048 bytes) never emits unchanged pointer.
    small = "x = 1\ny = 2\n"
    (workspace_dir / "small.py").write_text(small, encoding="utf-8")
    assert maybe_diff_read(store, ws, "small.py", current_text=small, start_line=1, end_line=2, session_id="s2") is None
    assert maybe_diff_read(store, ws, "small.py", current_text=small, start_line=1, end_line=2, session_id="s2") is None

    # Partial prior read [1, 50] followed by wider read [1, 150] must NOT hide lines 51..150.
    big = _make_large_python(150)
    (workspace_dir / "wide.py").write_text(big, encoding="utf-8")
    assert maybe_diff_read(store, ws, "wide.py", current_text=big, start_line=1, end_line=50, session_id="s2") is None
    assert maybe_diff_read(store, ws, "wide.py", current_text=big, start_line=1, end_line=150, session_id="s2") is None
    # Now [1, 150] IS recorded -> third read returns unchanged pointer!
    third = maybe_diff_read(store, ws, "wide.py", current_text=big, start_line=1, end_line=150, session_id="s2")
    assert third is not None and third.kind == "unchanged"


def test_diff_since_last_read_across_multiple_edits_and_growth(state_home, workspace_dir):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    v1 = _make_large_python(140)
    lines = v1.splitlines()
    v2_lines = list(lines)
    v2_lines[49] = "item_050 = 'updated_once'"
    v2 = "\n".join(v2_lines) + "\n"

    v3_lines = list(v2_lines)
    v3_lines.insert(10, "# inserted comment 1")
    v3_lines.insert(11, "# inserted comment 2")
    v3_lines[101] = "item_100 = 'updated_twice'"
    v3 = "\n".join(v3_lines) + "\n"

    (workspace_dir / "evolve.py").write_text(v1, encoding="utf-8")
    ledger = SessionReadLedger(ws.root, session_id="s-multi", ws=ws)

    # Initial read of V1 (1..140).
    assert ledger.maybe_diff_read(store, ws, "evolve.py", current_text=v1, start_line=1, end_line=140) is None
    sha1 = hashlib.sha256(v1.encode()).hexdigest()
    sha2 = hashlib.sha256(v2.encode()).hexdigest()
    sha3 = hashlib.sha256(v3.encode()).hexdigest()
    blob1 = "blob:" + store.put_blob(v1.encode())
    blob2 = "blob:" + store.put_blob(v2.encode())
    blob3 = "blob:" + store.put_blob(v3.encode())

    # Two sequential edits before next read: lastReadBlobRef must stay V1!
    e1 = ledger.note_edit(
        "evolve.py",
        before_sha256=sha1,
        before_blob_ref=blob1,
        after_sha256=sha2,
        after_blob_ref=blob2,
        total_lines=140,
    )
    e2 = ledger.note_edit(
        "evolve.py",
        before_sha256=sha2,
        before_blob_ref=blob2,
        after_sha256=sha3,
        after_blob_ref=blob3,
        total_lines=142,
    )
    assert e1 is not None and e2 is not None
    assert e2["editCountSinceRead"] == 2
    assert e2["lastReadBlobRef"] == blob1

    # Re-read full grown file (1..142) -> diffs directly from V1 to V3!
    diff_res = ledger.maybe_diff_read(
        store, ws, "evolve.py", current_text=v3, start_line=1, end_line=142
    )
    assert diff_res is not None
    assert diff_res.kind == "diff"
    assert diff_res.edit_count == 2
    assert diff_res.rendered_bytes <= diff_res.raw_bytes * 0.5
    assert diff_res.saved_bytes >= 512
    assert "+# inserted comment 1" in diff_res.rendered
    assert "+item_050 = 'updated_once'" in diff_res.rendered
    assert "+item_100 = 'updated_twice'" in diff_res.rendered
    expected_anchor = anchors.anchor(v3.splitlines())
    assert f"L1:142@{expected_anchor}" in diff_res.rendered
    assert "--lines 1:142" in diff_res.rendered
    assert store.get_blob(diff_res.blob_ref.removeprefix("blob:")) == v3.encode("utf-8")

    # Ledger updated to V3 with editCountSinceRead=0 -> next identical read is unchanged!
    after_entry = ledger.get_entry("evolve.py")
    assert after_entry is not None
    assert after_entry["editCountSinceRead"] == 0
    assert after_entry["sha256"] == sha3
    unchanged = ledger.maybe_diff_read(
        store, ws, "evolve.py", current_text=v3, start_line=1, end_line=142
    )
    assert unchanged is not None and unchanged.kind == "unchanged"


def test_subrange_diff_uses_true_file_line_numbers_and_gates_savings(
    state_home, workspace_dir
):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    v1 = _make_large_python(180)
    v2_lines = v1.splitlines()
    v2_lines[79] = "item_080 = 'edited_line_80'"
    v2 = "\n".join(v2_lines) + "\n"
    (workspace_dir / "slice.py").write_text(v1, encoding="utf-8")

    ledger = SessionReadLedger(ws.root, session_id="s-sub", ws=ws)
    # Read subrange [40, 140].
    assert ledger.maybe_diff_read(store, ws, "slice.py", current_text=v1, start_line=40, end_line=140) is None
    ledger.note_edit(
        "slice.py",
        before_sha256=hashlib.sha256(v1.encode()).hexdigest(),
        after_sha256=hashlib.sha256(v2.encode()).hexdigest(),
        total_lines=180,
    )

    # Re-read subrange [40, 140] -> unified diff header has real line ~78, not ~38!
    res = ledger.maybe_diff_read(store, ws, "slice.py", current_text=v2, start_line=40, end_line=140)
    assert res is not None and res.kind == "diff"
    assert "@@ -78," in res.rendered
    assert "+item_080 = 'edited_line_80'" in res.rendered

    # Heavy rewrite (> 50% diff) fails ratio gate and returns None while updating ledger.
    v3 = _make_large_python(180, prefix="rewritten")
    ledger.note_edit(
        "slice.py",
        before_sha256=hashlib.sha256(v2.encode()).hexdigest(),
        after_sha256=hashlib.sha256(v3.encode()).hexdigest(),
        total_lines=180,
    )
    heavy = ledger.maybe_diff_read(store, ws, "slice.py", current_text=v3, start_line=40, end_line=140)
    assert heavy is None
    # Ledger still updated to V3!
    assert ledger.get_entry("slice.py")["sha256"] == hashlib.sha256(v3.encode()).hexdigest()


def test_revert_edit_is_recognized_as_unchanged(state_home, workspace_dir):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    v1 = _make_large_python(120)
    v2 = v1.replace("item_010", "item_010_temp")
    (workspace_dir / "rev.py").write_text(v1, encoding="utf-8")

    ledger = SessionReadLedger(ws.root, session_id="s-rev", ws=ws)
    assert ledger.maybe_diff_read(store, ws, "rev.py", current_text=v1, start_line=1, end_line=120) is None
    ledger.note_edit("rev.py", after_sha256=hashlib.sha256(v2.encode()).hexdigest(), total_lines=120)
    ledger.note_edit("rev.py", after_sha256=hashlib.sha256(v1.encode()).hexdigest(), total_lines=120)

    res = ledger.maybe_diff_read(store, ws, "rev.py", current_text=v1, start_line=1, end_line=120)
    assert res is not None and res.kind == "unchanged"


def test_read_delta_redacts_secrets_and_refuses_forbidden_paths(
    state_home, workspace_dir, tmp_path
):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    outside = tmp_path / "outside.py"
    outside.write_text(_make_large_python(100), encoding="utf-8")
    (workspace_dir / "escape.py").symlink_to(outside)
    (workspace_dir / ".env").write_text("SECRET=1\n" * 300, encoding="utf-8")
    (workspace_dir / "link_env.py").symlink_to(workspace_dir / ".env")
    (workspace_dir / ".npmrc").write_text("token=1\n" * 300, encoding="utf-8")

    ledger = SessionReadLedger(ws.root, session_id="s-sec", ws=ws)
    for forbidden in (str(outside), "../outside.py", "escape.py", ".env", "link_env.py", ".npmrc", "secrets/a.py"):
        assert ledger.maybe_diff_read(
            store, ws, forbidden, current_text=_make_large_python(100), start_line=1, end_line=100
        ) is None
        assert ledger.record_read(forbidden, sha256="a" * 64, blob_ref="blob:" + "a" * 64, total_lines=10) is None
        assert ledger.note_edit(forbidden, after_sha256="b" * 64, total_lines=10) is None
    assert not ledger.path.exists()

    # Inline API token in a normal source file must be redacted in diff output.
    v1 = _make_large_python(120)
    v2_lines = v1.splitlines()
    v2_lines[20] = "TOKEN = 'ghp_1234567890abcdef1234567890abcdef1234'"
    v2 = "\n".join(v2_lines) + "\n"
    (workspace_dir / "ok.py").write_text(v1, encoding="utf-8")
    assert ledger.maybe_diff_read(store, ws, "ok.py", current_text=v1, start_line=1, end_line=120) is None
    ledger.note_edit("ok.py", after_sha256=hashlib.sha256(v2.encode()).hexdigest(), total_lines=120)
    diff = ledger.maybe_diff_read(store, ws, "ok.py", current_text=v2, start_line=1, end_line=120)
    assert diff is not None
    assert "ghp_1234567890abcdef1234567890abcdef1234" not in diff.rendered


def test_read_ledger_enforces_lru_cap_of_64_and_persists_across_instances(
    state_home, workspace_dir
):
    ws = make_ws(workspace_dir)
    ledger = SessionReadLedger(ws.root, session_id="s-lru", ws=ws)
    for i in range(MAX_LEDGER_ENTRIES + 16):
        rel = f"file_{i:03d}.py"
        sha = hashlib.sha256(rel.encode()).hexdigest()
        ledger.record_read(rel, sha256=sha, blob_ref="blob:" + sha, total_lines=10, start_line=1, end_line=10)

    # Fresh instance sees exact bounded persisted state.
    reloaded = SessionReadLedger(ws.root, session_id="s-lru", ws=ws)
    raw = json.loads(reloaded.path.read_text(encoding="utf-8"))
    assert len(raw["entries"]) == MAX_LEDGER_ENTRIES
    assert "file_000.py" not in raw["entries"]
    assert f"file_{MAX_LEDGER_ENTRIES + 15:03d}.py" in raw["entries"]


def test_record_on_miss_false_leaves_ledger_untouched_on_miss_and_updates_on_hit(
    state_home, workspace_dir
):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    text = _make_large_python(240)
    (workspace_dir / "paged.py").write_text(text, encoding="utf-8")

    ledger = SessionReadLedger(ws.root, session_id="s-paged", ws=ws)

    # 1. Over-budget first read of 1..240 with record_on_miss=False:
    #    must return None AND must NOT record 1..240 in the ledger.
    miss = ledger.maybe_diff_read(
        store, ws, "paged.py", current_text=text, start_line=1, end_line=240,
        record_on_miss=False,
    )
    assert miss is None
    assert ledger.get_entry("paged.py") is None

    # Caller cuts the emitted response to 1..94 and records only the seen window.
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    blob_ref = "blob:" + store.put_blob(text.encode("utf-8"))
    ledger.record_read(
        "paged.py", sha256=sha, blob_ref=blob_ref, total_lines=240,
        start_line=1, end_line=94,
    )

    # 2. Requesting unseen page 2 (95..154) with record_on_miss=False MUST miss
    #    (never falsely withheld as unchanged!) and keep ledger at [[1, 94]].
    page2 = maybe_diff_read(
        store, ws, "paged.py", current_text=text, start_line=95, end_line=154,
        session_id="s-paged", record_on_miss=False,
    )
    assert page2 is None
    assert ledger.get_entry("paged.py")["ranges"] == [[1, 94]]

    # 3. After an edit, a HIT on seen range 1..94 with record_on_miss=False
    #    MUST still update the ledger to the new sha and reset editCountSinceRead.
    v2_lines = text.splitlines()
    v2_lines[10] = "item_011 = 'updated_on_page_1'"
    v2 = "\n".join(v2_lines) + "\n"
    v2_sha = hashlib.sha256(v2.encode("utf-8")).hexdigest()
    ledger.note_edit("paged.py", before_sha256=sha, after_sha256=v2_sha, total_lines=240)
    hit = ledger.maybe_diff_read(
        store, ws, "paged.py", current_text=v2, start_line=1, end_line=94,
        record_on_miss=False,
    )
    assert hit is not None and hit.kind == "diff"
    updated = ledger.get_entry("paged.py")
    assert updated is not None
    assert updated["sha256"] == v2_sha
    assert updated["editCountSinceRead"] == 0


def test_safe_workspace_rel_rejects_bouncing_symlinks_with_and_without_ws(
    state_home, workspace_dir
):
    from ctx.read_delta import safe_workspace_rel

    ws = make_ws(workspace_dir)
    normal = workspace_dir / "normal.py"
    normal.write_text("x = 1\n", encoding="utf-8")
    sub = workspace_dir / "sub"
    sub.mkdir()
    outside = workspace_dir.parent / "outside"
    outside.mkdir()

    # Relative symlink bouncing outside root then back into workspace.
    (sub / "bounce.py").symlink_to(f"../../outside/../{workspace_dir.name}/normal.py")
    # Absolute symlink starting inside root and bouncing outside then back in.
    (sub / "abs_bounce.py").symlink_to(
        f"{workspace_dir.resolve()}/sub/../../outside/../{workspace_dir.name}/normal.py"
    )
    # Safe intra-workspace symlink that never climbs above root.
    (sub / "good_link.py").symlink_to("../normal.py")

    for bad in ("sub/bounce.py", "sub/abs_bounce.py"):
        assert safe_workspace_rel(ws.root, bad, ws=ws) is None
        assert safe_workspace_rel(ws.root, bad, ws=None) is None

    assert safe_workspace_rel(ws.root, "sub/good_link.py", ws=ws) == "sub/good_link.py"
    assert safe_workspace_rel(ws.root, "sub/good_link.py", ws=None) == "sub/good_link.py"

