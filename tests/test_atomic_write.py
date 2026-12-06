"""Acceptance tests for shared atomic writes (src/ctx/_atomic.py) and A-CAP-3
crash fault injection against ctx.store."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest
from conftest import make_store, make_ws

SRC = Path(__file__).resolve().parent.parent / "src"


def test_atomic_module_is_stdlib_leaf_and_syncs_file_then_replace_then_dir(
    tmp_path, monkeypatch
) -> None:
    """src/ctx/_atomic.py must import no ctx modules or heavy stdlib modules,
    and must fsync file -> replace -> fsync parent directory in order."""
    from ctx import _atomic

    src_text = (SRC / "ctx" / "_atomic.py").read_text(encoding="utf-8")
    tree = ast.parse(src_text)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "ctx" not in imported
    assert imported <= {"__future__", "os"}, f"unexpected imports in _atomic.py: {imported}"

    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace
    real_fsync_dir = _atomic.fsync_dir

    def spy_fsync(fd: int) -> None:
        events.append("file_fsync")
        real_fsync(fd)

    def spy_replace(src, dst) -> None:
        events.append("replace")
        real_replace(src, dst)

    def spy_fsync_dir(directory) -> None:
        events.append("dir_fsync")
        real_fsync_dir(directory)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "replace", spy_replace)
    monkeypatch.setattr(_atomic, "fsync_dir", spy_fsync_dir)

    target = tmp_path / "sub" / "hello.txt"
    _atomic.atomic_write(target, "hello atomic\n", prefix=".unit-", mode=0o600)
    assert target.read_text(encoding="utf-8") == "hello atomic\n"
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert events[:3] == ["file_fsync", "replace", "dir_fsync"]
    else:
        assert events[:2] == ["file_fsync", "replace"]
    assert not list(target.parent.glob(".unit-*"))


def test_store_manifest_crash_between_write_and_replace_preserves_last_good_generation(
    state_home, workspace_dir, monkeypatch
) -> None:
    """A-CAP-3 fault injection: crashing between temp-file write/fsync and
    os.replace leaves the previous good generation intact, leaves no partially
    published manifest on disk or in the catalog, and cleans temp files on
    in-process failure."""
    from ctx.execution import run_capture
    from ctx.store import Store, _atomic_write, canonical_json

    ws = make_ws(workspace_dir)
    store = make_store(ws)
    try:
        # Generation 1: publish a valid run manifest.
        cap1 = run_capture(ws, [sys.executable, "-c", "print('gen-1')"], store=store)
        gen1_path = store.manifest_dir / f"{cap1.manifest_id}.json"
        gen1_bytes = gen1_path.read_bytes()
        assert json.loads(gen1_bytes)["id"] == f"sha256:{cap1.manifest_id}"

        # Fault injection A (in-process): crash right before os.replace when
        # publishing generation 2 via store.put_manifest.
        gen2_body = dict(cap1.manifest)
        gen2_body.pop("id", None)
        gen2_body["argv"] = ["echo", "gen-2"]
        expected_gen2_id = None

        real_replace = os.replace
        replace_called = False

        def crash_before_replace(src, dst):
            nonlocal replace_called
            replace_called = True
            # Verify the temp file was fully written before the crash.
            assert Path(src).is_file()
            assert Path(src).read_bytes() == canonical_json(
                {**gen2_body, "id": f"sha256:{Path(dst).stem}"}
            )
            raise RuntimeError("injected crash between write and replace")

        monkeypatch.setattr(os, "replace", crash_before_replace)
        with pytest.raises(RuntimeError, match="injected crash"):
            store.put_manifest(gen2_body, kind="run")
        monkeypatch.setattr(os, "replace", real_replace)

        assert replace_called is True
        # Generation 1 survives untouched; no partial manifest or .tmp leftovers.
        assert gen1_path.read_bytes() == gen1_bytes
        assert store.get_manifest(cap1.manifest_id)["id"] == f"sha256:{cap1.manifest_id}"
        assert not list(store.manifest_dir.glob(".tmp-*"))
        manifest_files = sorted(p.name for p in store.manifest_dir.glob("*.json"))
        assert manifest_files == [f"{cap1.manifest_id}.json"]

        # Fault injection B (in-process overwrite of an existing target path):
        # crash between write and replace keeps the exact last-good bytes.
        def crash_overwrite(src, dst):
            assert Path(src).is_file()
            raise RuntimeError("injected crash overwriting existing target")

        monkeypatch.setattr(os, "replace", crash_overwrite)
        with pytest.raises(RuntimeError, match="injected crash"):
            _atomic_write(gen1_path, b'{"corrupted_overwrite": true}')
        monkeypatch.setattr(os, "replace", real_replace)

        assert gen1_path.read_bytes() == gen1_bytes
        assert not list(store.manifest_dir.glob(".tmp-*"))
    finally:
        store.close()

    # Fault injection C (hard process death via os._exit(137) between fsync and
    # os.replace in a fresh subprocess, POSIX): previous generation survives and
    # every published manifest file on disk parses as valid JSON.
    if os.name == "posix":
        child_script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            "from ctx.execution import run_capture\n"
            "from ctx.store import Store\n"
            "from ctx.workspace import resolve_workspace\n"
            "ws = resolve_workspace(sys.argv[1])\n"
            "store = Store(ws.workspace_id)\n"
            "cap_ok = run_capture(ws, [sys.executable, '-c', 'print(\"gen-child-1\")'], store=store)\n"
            "sys.stdout.write(cap_ok.manifest_id + '\\n')\n"
            "sys.stdout.flush()\n"
            "real_replace = os.replace\n"
            "def hard_crash(src, dst):\n"
            "    if str(dst).endswith('.json'):\n"
            "        os._exit(137)\n"
            "    return real_replace(src, dst)\n"
            "os.replace = hard_crash\n"
            "body = dict(cap_ok.manifest)\n"
            "body.pop('id', None)\n"
            "body['argv'] = ['echo', 'gen-child-2-never-published']\n"
            "store.put_manifest(body, kind='run')\n"
        )
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(SRC) + (os.pathsep + existing_pp if existing_pp else "")
        env["CTX_STATE_HOME"] = str(state_home)
        proc = subprocess.run(
            [sys.executable, "-c", child_script, str(workspace_dir)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert proc.returncode == 137, (proc.returncode, proc.stdout, proc.stderr)
        good_mid = proc.stdout.strip().splitlines()[-1]

        reopened = Store(ws.workspace_id)
        try:
            loaded = reopened.get_manifest(good_mid)
            assert loaded["id"] == f"sha256:{good_mid}"
            for mf in reopened.manifest_dir.glob("*.json"):
                doc = json.loads(mf.read_text(encoding="utf-8"))
                assert doc["argv"] != ["echo", "gen-child-2-never-published"]
        finally:
            reopened.close()


def test_migrated_helpers_preserve_mode_return_value_and_temp_suffix(tmp_path, monkeypatch) -> None:
    """All five migrated helpers keep their documented contracts."""
    import threading
    from ctx import edit_delta, mcp_sdk, read_delta, rescue, store

    # 1. store._atomic_write
    p_store = tmp_path / "store.json"
    store._atomic_write(p_store, b'{"ok":1}')
    assert p_store.read_bytes() == b'{"ok":1}'

    # 2. edit_delta._atomic_write_bytes (mode 0600, custom prefix)
    p_edit = tmp_path / "edit.bin"
    edit_delta._atomic_write_bytes(p_edit, b"delta-bytes", prefix=".custom-ed-")
    assert p_edit.read_bytes() == b"delta-bytes"
    if os.name == "posix":
        assert stat.S_IMODE(p_edit.stat().st_mode) == 0o600

    # 3. read_delta._atomic_write_json (mode 0600, sorted canonical JSON + newline)
    p_read = tmp_path / "read.json"
    read_delta._atomic_write_json(p_read, {"z": 1, "a": 2})
    assert p_read.read_bytes() == b'{"a":2,"z":1}\n'
    if os.name == "posix":
        assert stat.S_IMODE(p_read.stat().st_mode) == 0o600

    # 4. mcp_sdk._atomic_write (returns bool, skips identical content)
    p_sdk = tmp_path / "mod.py"
    assert mcp_sdk._atomic_write(p_sdk, "X = 1\n") is True
    assert mcp_sdk._atomic_write(p_sdk, "X = 1\n") is False
    assert mcp_sdk._atomic_write(p_sdk, "X = 2\n") is True
    assert p_sdk.read_text(encoding="utf-8") == "X = 2\n"

    # 5. rescue.RescueState._write_atomic (preserves per-thread .<pid>.<tid>.tmp suffix)
    seen_tmps: list[str] = []
    real_replace = os.replace

    def spy_replace(src, dst):
        seen_tmps.append(str(src))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    rs = rescue.RescueState(tmp_path / "rescue-state", threshold_pct=70)
    try:
        target = tmp_path / "rescue-state" / "rescue.json"
        rs._write_atomic(target, b'{"epochs":0}')
        assert target.read_bytes() == b'{"epochs":0}'
        expected_suffix = f".{os.getpid()}.{threading.get_ident()}.tmp"
        assert seen_tmps and seen_tmps[-1].endswith(expected_suffix), seen_tmps
    finally:
        rs.close()
