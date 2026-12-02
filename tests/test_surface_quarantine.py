"""ctx.surface_quarantine: recorded-before-moved, verified-after-restored,
never-overwrite, idempotent, locked. Hermetic: a tmp HOME (conftest) and a
tmp catalog; nothing outside tmp_path is touched."""

from __future__ import annotations

import errno
import json
import os
import stat
from pathlib import Path

import pytest

from ctx import surface_quarantine as sq


@pytest.fixture(autouse=True)
def catalog(tmp_path, monkeypatch):
    cat = tmp_path / "catalog"
    monkeypatch.setenv("CTX_CATALOG_HOME", str(cat))
    try:  # W2's catalog_home honours $CTX_CATALOG_HOME; pin it either way
        import ctx.skill_catalog as skc

        monkeypatch.setattr(skc, "catalog_home", lambda: cat)
    except ImportError:
        pass
    assert str(sq.catalog_home()).startswith(str(tmp_path))
    return cat


def _skill(root: Path, name: str) -> Path:
    d = root / name
    (d / "scripts").mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\nbody\n")
    run = d / "scripts" / "run.sh"
    run.write_text("#!/bin/sh\necho hi\n")
    run.chmod(0o755)
    (d / "link").symlink_to("SKILL.md")
    return d


def _snap(root: Path) -> dict[str, tuple]:
    out = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_symlink():
            out[rel] = ("L", os.readlink(p))
        elif p.is_file():
            out[rel] = ("F", p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
        else:
            out[rel] = ("D",)
    return out


@pytest.fixture()
def skills_root(tmp_path):
    root = Path(os.environ["HOME"]) / ".gemini" / "skills"
    for n in ("ctx-harness", "pstack", "dstack"):
        _skill(root, n)
    return root


def _roots(root: Path):
    return [("antigravity", "user", root)]


def test_quarantine_then_restore_is_byte_identical_and_idempotent(skills_root, catalog):
    before = _snap(skills_root)
    res = sq.quarantine(_roots(skills_root))
    assert sorted(r["name"] for r in res if r["status"] == "moved") == ["dstack", "pstack"]
    assert sorted(p.name for p in skills_root.iterdir()) == ["ctx-harness"]   # keep set stays
    assert (catalog / "skills" / "antigravity--pstack" / "SKILL.md").is_file()
    rows = [json.loads(line) for line in sq.ledger_path().read_text().splitlines()]
    assert all(r["schema"] == "ctx.quarantine/v1" and len(r["tree_sha256"]) == 64 for r in rows)
    assert {r["mode"] for r in rows} == {"persistent"}
    back = sq.restore()
    assert {r["status"] for r in back} == {"restored"}
    assert _snap(skills_root) == before
    assert sq.restore() == []                                  # idempotent
    assert sq.pending() == []


def test_restore_refuses_occupied_origin_and_keeps_the_copy(skills_root, catalog):
    sq.quarantine(_roots(skills_root))
    occupant = skills_root / "pstack"
    occupant.mkdir()
    (occupant / "SKILL.md").write_text("someone else's\n")
    res = {r["name"]: r for r in sq.restore()}
    assert res["pstack"]["status"] == "refused" and "occupied" in res["pstack"]["reason"]
    assert (occupant / "SKILL.md").read_text() == "someone else's\n"     # never overwritten
    assert (catalog / "skills" / "antigravity--pstack").is_dir()
    assert [r["name"] for r in sq.pending()] == ["pstack"]
    (occupant / "SKILL.md").unlink()
    occupant.rmdir()
    assert [r["status"] for r in sq.restore()] == ["restored"]


def test_cross_filesystem_move_copies_verifies_and_removes(skills_root, catalog, monkeypatch):
    before = _snap(skills_root)
    real = os.rename

    def exdev(src, dst):
        if Path(src).name in ("pstack", "dstack") or "--" in Path(src).name:
            raise OSError(errno.EXDEV, "cross-device link")
        return real(src, dst)

    monkeypatch.setattr(sq.os, "rename", exdev)
    assert {r["status"] for r in sq.quarantine(_roots(skills_root))} == {"moved"}
    assert not (skills_root / "pstack").exists()
    assert {r["status"] for r in sq.restore()} == {"restored"}
    assert _snap(skills_root) == before


def test_row_is_recorded_before_the_move_and_aborted_on_failure(skills_root, monkeypatch):
    def boom(src, dst, expected):
        assert any(r.get("origin_path") == str(src) for r in sq.read_ledger())  # already recorded
        raise OSError("disk full")

    monkeypatch.setattr(sq, "_move_tree", boom)
    res = sq.quarantine(_roots(skills_root))
    assert {r["status"] for r in res} == {"failed"}
    assert sq.pending() == []
    assert (skills_root / "pstack" / "SKILL.md").is_file()


def test_crash_between_record_and_move_is_not_moved(skills_root, monkeypatch):
    def crash(src, dst, expected):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(sq, "_move_tree", crash)
        with pytest.raises(KeyboardInterrupt):
            sq.quarantine(_roots(skills_root))
    assert len(sq.pending()) == 1
    assert [r["status"] for r in sq.restore()] == ["not-moved"]
    assert sq.pending() == []


def test_swap_file_restores_bytes_or_absence(tmp_path):
    f = tmp_path / "cfg" / "mcp_config.json"
    f.parent.mkdir()
    original = b'{\n  "mcpServers": {"a": {}}   \n}'
    f.write_bytes(original)
    f.chmod(0o640)
    sq.swap_file(f, b"{}\n", host="antigravity")
    assert f.read_bytes() == b"{}\n"
    assert [r["status"] for r in sq.restore()] == ["restored"]
    assert f.read_bytes() == original and stat.S_IMODE(f.stat().st_mode) == 0o640
    g = tmp_path / "cfg" / "absent.json"
    sq.swap_file(g, b"{}\n", host="antigravity")
    assert g.exists()
    sq.restore()
    assert not g.exists()


def test_session_rows_of_a_live_session_are_skipped(skills_root):
    import fcntl

    sq.quarantine(_roots(skills_root), mode="session")
    lock = sq._session_lock_path("antigravity")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)   # another "process" holds it
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        res = sq.restore()
        assert {r["status"] for r in res} == {"live-session"}
        assert len(sq.pending()) == 2
        with sq.session("antigravity") as owned:
            assert owned is False                       # and a second launch is refused
    finally:
        os.close(fd)
    assert {r["status"] for r in sq.restore()} == {"restored"}   # stale now: restored


def test_collision_in_catalog_is_refused(skills_root, catalog):
    (catalog / "skills" / "antigravity--pstack").mkdir(parents=True)
    res = {r["name"]: r["status"] for r in sq.quarantine(_roots(skills_root))}
    assert res == {"dstack": "moved", "pstack": "refused"}
    assert (skills_root / "pstack").is_dir()
