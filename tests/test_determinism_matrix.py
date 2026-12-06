"""Acceptance tests for A-DET-2 (environment-variation golden matrix) and
A-DET-3 (canonical JSON keys and coordinate ordering across manifests, blobs
and result sets)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from conftest import make_store, make_ws

SRC = Path(__file__).resolve().parent.parent / "src"

_PYTEST_FIXTURE = (
    "============================= test session starts ==============================\n"
    "collected 3 items\n\n"
    "test_alpha.py ..F\n\n"
    "=================================== FAILURES ===================================\n"
    "_____________________________ test_timeout _____________________________\n"
    "E   TimeoutError: deadline exceeded\n"
    "FAILED test_alpha.py::test_timeout - TimeoutError: deadline exceeded\n"
    "========================= 1 failed, 2 passed in 0.12s =========================\n"
)

_TEXT_FIXTURE = (
    "\x1b[31mERROR\x1b[0m: deterministic payload line 1\n"
    "INFO: line 2 with unicode café — naïve\n"
    "WARN: line 3 trailing note\n"
)

_SUBPROCESS_HARNESS = r"""
import json
import os
from pathlib import Path
import sys

from ctx.digest import render_run_digest
from ctx.execution import run_capture
from ctx.retrieval import Selector, get, search
from ctx.store import Store
from ctx.textutil import short_id
from ctx.workspace import resolve_workspace

repo = Path(sys.argv[1]).resolve()
mode = sys.argv[2]
ws = resolve_workspace(str(repo))
store = Store(ws.workspace_id)
try:
    if mode == "capture":
        cap_pytest = run_capture(
            ws, [sys.executable, "emit_fixture.py", "pytest"], store=store
        )
        d_pytest, m_pytest = render_run_digest(store, ws, cap_pytest.manifest)
        pytest_id = m_pytest["id"].removeprefix("sha256:")
        pytest_manifest_raw = (
            store.manifest_dir / f"{pytest_id}.json"
        ).read_text(encoding="utf-8")

        cap_text = run_capture(
            ws, [sys.executable, "emit_fixture.py", "text"], store=store
        )
        d_text, m_text = render_run_digest(store, ws, cap_text.manifest)
        text_id = m_text["id"].removeprefix("sha256:")
        text_manifest_raw = (
            store.manifest_dir / f"{text_id}.json"
        ).read_text(encoding="utf-8")

        search_out = search(store, ws, "repo", ["NEEDLE_TOKEN"])
        out = {
            "workspace_id": ws.workspace_id,
            "pytest_id": pytest_id,
            "pytest_handle": f"run:{short_id(pytest_id)}",
            "pytest_digest": d_pytest,
            "pytest_bytes_hash": m_pytest["digest"]["bytesHash"],
            "pytest_manifest_raw": pytest_manifest_raw,
            "text_id": text_id,
            "text_handle": f"run:{short_id(text_id)}",
            "text_digest": d_text,
            "text_bytes_hash": m_text["digest"]["bytesHash"],
            "text_manifest_raw": text_manifest_raw,
            "search_out": search_out,
        }
        sys.stdout.write(json.dumps(out, sort_keys=True))
    elif mode == "reload":
        run_handle = sys.argv[3]
        short = run_handle.removeprefix("run:")
        manifest = store.get_manifest(short)
        digest, updated = render_run_digest(store, ws, manifest)
        retrieved = get(store, ws, f"{run_handle}#stdout", Selector(lines=(1, 20)))
        out = {
            "workspace_id": ws.workspace_id,
            "resolved_id": updated["id"].removeprefix("sha256:"),
            "digest": digest,
            "bytes_hash": updated["digest"]["bytesHash"],
            "retrieved": retrieved,
        }
        sys.stdout.write(json.dumps(out, sort_keys=True))
    else:
        raise SystemExit(f"unknown mode: {mode}")
finally:
    store.close()
"""


def _build_fixture_repo(repo_dir: Path, *, use_git: bool) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    if not use_git:
        (repo_dir / "ctx.toml").write_text(
            'version = 1\nrepo_key = "det-matrix-fixture-v1"\n', encoding="utf-8"
        )
    else:
        (repo_dir / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    (repo_dir / "pytest_fixture.txt").write_text(_PYTEST_FIXTURE, encoding="utf-8")
    (repo_dir / "text_fixture.txt").write_text(_TEXT_FIXTURE, encoding="utf-8")
    (repo_dir / "emit_fixture.py").write_text(
        "import sys\n"
        "kind = sys.argv[1]\n"
        "name = 'pytest_fixture.txt' if kind == 'pytest' else 'text_fixture.txt'\n"
        "sys.stdout.write(open(name, encoding='utf-8').read())\n"
        "if kind == 'pytest':\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )
    (repo_dir / "z_mod.py").write_text(
        "alpha = 1\nNEEDLE_TOKEN = 'z-line-2'\nNEEDLE_TOKEN = 'z-line-3'\n",
        encoding="utf-8",
    )
    (repo_dir / "a_mod.py").write_text(
        "NEEDLE_TOKEN = 'a-line-1'\nother = 2\n",
        encoding="utf-8",
    )
    (repo_dir / "pkg").mkdir()
    (repo_dir / "pkg" / "m_mod.py").write_text(
        "x = 0\nNEEDLE_TOKEN = 'm-line-2'\n",
        encoding="utf-8",
    )
    if use_git:
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.com",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.com",
            "GIT_AUTHOR_DATE": "2025-01-02T03:04:05Z",
            "GIT_COMMITTER_DATE": "2025-01-02T03:04:05Z",
        }
        subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True, env=git_env)
        subprocess.run(["git", "config", "user.name", "Fixture"], cwd=repo_dir, check=True)
        subprocess.run(
            ["git", "config", "user.email", "fixture@example.com"], cwd=repo_dir, check=True
        )
        subprocess.run(
            ["git", "remote", "add", "origin", "https://example.com/org/det-fixture.git"],
            cwd=repo_dir,
            check=True,
        )
        subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, env=git_env)
        subprocess.run(
            ["git", "-c", "gc.auto=0", "-c", "maintenance.auto=0", "commit", "-qm", "fixture"],
            cwd=repo_dir,
            check=True,
            env=git_env,
        )


def _child_env(
    state_home: Path,
    *,
    tz: str,
    lang: str,
    lc_all: str,
    hash_seed: str,
) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("CTX_PRIVATE_LEDGERS_ALL", None)
    env.pop("CTX_CONVERSATION_ID", None)
    env.pop("CTX_TURN_ID", None)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + existing_pp if existing_pp else "")
    env["CTX_STATE_HOME"] = str(state_home)
    env["TZ"] = tz
    env["LANG"] = lang
    env["LC_ALL"] = lc_all
    env["PYTHONHASHSEED"] = hash_seed
    return env


def _run_cell(
    repo_dir: Path,
    state_home: Path,
    *,
    tz: str,
    lang: str,
    lc_all: str,
    hash_seed: str,
    mode: str = "capture",
    extra_args: tuple[str, ...] = (),
) -> dict:
    proc = subprocess.run(
        [sys.executable, "-c", _SUBPROCESS_HARNESS, str(repo_dir), mode, *extra_args],
        cwd=repo_dir,
        env=_child_env(state_home, tz=tz, lang=lang, lc_all=lc_all, hash_seed=hash_seed),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"cell ({tz}, {lang}, {lc_all}, seed={hash_seed}, path={repo_dir}) failed:\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


def test_environment_variation_golden_matrix(tmp_path) -> None:
    """A-DET-2: byte-identical digests, handles, and manifests across TZ,
    LANG/LC_ALL, PYTHONHASHSEED, copied clone path, and fresh interpreter."""
    has_git = shutil.which("git") is not None
    repo_a = tmp_path / "clone_alpha" / "repo"
    _build_fixture_repo(repo_a, use_git=has_git)
    repo_b = tmp_path / "deep" / "nested" / "clone_beta" / "alt-checkout"
    shutil.copytree(repo_a, repo_b)

    state_shared = tmp_path / "state_shared"
    cells = [
        ("utc-c-seed0-pathA", repo_a, state_shared, "UTC", "C", "C", "0"),
        (
            "la-c-seed42-pathA",
            repo_a,
            tmp_path / "state_2",
            "America/Los_Angeles",
            "C",
            "C",
            "42",
        ),
        (
            "tokyo-utf8-seed1337-pathA",
            repo_a,
            tmp_path / "state_3",
            "Asia/Tokyo",
            "C.UTF-8",
            "C.UTF-8",
            "1337",
        ),
        (
            "chatham-posix-seed999999-pathA",
            repo_a,
            tmp_path / "state_4",
            "Pacific/Chatham",
            "POSIX",
            "POSIX",
            "999999",
        ),
        (
            "berlin-utf8-seed7-pathB",
            repo_b,
            tmp_path / "state_5",
            "Europe/Berlin",
            "C.UTF-8",
            "C.UTF-8",
            "7",
        ),
        (
            "ny-c-seed314159-restart-shared-state",
            repo_a,
            state_shared,
            "America/New_York",
            "C",
            "C",
            "314159",
        ),
    ]

    results = [
        (
            label,
            _run_cell(
                repo,
                state,
                tz=tz,
                lang=lang,
                lc_all=lc_all,
                hash_seed=seed,
            ),
        )
        for label, repo, state, tz, lang, lc_all, seed in cells
    ]

    base_label, base = results[0]
    for label, cur in results[1:]:
        for field in (
            "workspace_id",
            "pytest_id",
            "pytest_handle",
            "pytest_digest",
            "pytest_bytes_hash",
            "pytest_manifest_raw",
            "text_id",
            "text_handle",
            "text_digest",
            "text_bytes_hash",
            "text_manifest_raw",
            "search_out",
        ):
            assert cur[field] == base[field], (
                f"determinism mismatch on {field!r} between {base_label} and {label}"
            )

    # Confirm no clone path or state path leaked into any visible output.
    for forbidden in (str(repo_a), str(repo_b), str(state_shared)):
        assert forbidden not in base["pytest_digest"]
        assert forbidden not in base["text_digest"]
        assert forbidden not in base["search_out"]

    # Explicitly exercise process-restart retrieval against the persisted store
    # under a different TZ, locale, PYTHONHASHSEED, and copied clone path.
    reloaded = _run_cell(
        repo_b,
        state_shared,
        tz="Pacific/Auckland",
        lang="C.UTF-8",
        lc_all="C.UTF-8",
        hash_seed="271828",
        mode="reload",
        extra_args=(base["pytest_handle"],),
    )
    assert reloaded["workspace_id"] == base["workspace_id"]
    assert reloaded["resolved_id"] == base["pytest_id"]
    assert reloaded["digest"] == base["pytest_digest"]
    assert reloaded["bytes_hash"] == base["pytest_bytes_hash"]
    assert "TimeoutError: deadline exceeded" in reloaded["retrieved"]


def _assert_canonical_json_bytes(raw: bytes, label: str) -> dict:
    """Assert raw JSON bytes have recursively sorted keys and canonical compact
    serialization (matching ``ctx.store.canonical_json``)."""
    seen_unsorted: list[list[str]] = []

    def _check_pairs(pairs: list[tuple[str, object]]) -> dict:
        keys = [k for k, _ in pairs]
        if keys != sorted(keys):
            seen_unsorted.append(keys)
        return dict(pairs)

    parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_check_pairs)
    assert not seen_unsorted, f"{label}: unsorted JSON object keys: {seen_unsorted}"
    expected = json.dumps(
        parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    assert raw == expected, f"{label}: non-canonical JSON serialization"
    assert isinstance(parsed, dict)
    return parsed


def test_canonical_json_keys_and_coordinate_order(state_home, tmp_path) -> None:
    """A-DET-3: manifests, derived JSON blobs, and result sets serialize JSON
    keys canonically and order result coordinates deterministically."""
    from ctx.checkpoint import create_checkpoint
    from ctx.digest import render_run_digest
    from ctx.execution import run_capture, snapshot_file
    from ctx.plan_exec import execute_plan
    from ctx.query import run_query
    from ctx.retrieval import search

    repo = tmp_path / "canon_repo"
    repo.mkdir()
    (repo / "ctx.toml").write_text('version = 1\nrepo_key = "canon-det-3"\n', encoding="utf-8")

    # Create files intentionally out of lexicographic order to catch FS-order leaks.
    (repo / "z_last.py").write_text(
        "def z_fn():\n    # COORD_MARK second\n    return 'COORD_MARK third'\n",
        encoding="utf-8",
    )
    (repo / "a_first.py").write_text(
        "# COORD_MARK first\ndef a_fn():\n    return 1\n",
        encoding="utf-8",
    )
    (repo / "m_dir").mkdir()
    (repo / "m_dir" / "b_sub.py").write_text(
        "x = 'COORD_MARK sub-b'\n",
        encoding="utf-8",
    )
    (repo / "m_dir" / "a_sub.py").write_text(
        "y = 'COORD_MARK sub-a'\n",
        encoding="utf-8",
    )

    ws = make_ws(repo)
    store = make_store(ws)
    try:
        # 1. Run manifest (both capture and post-digest manifest).
        cap = run_capture(
            ws,
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('out COORD_MARK\\n'); "
                "sys.stderr.write('err COORD_MARK\\n')",
            ],
            store=store,
        )
        raw_cap = (store.manifest_dir / f"{cap.manifest_id}.json").read_bytes()
        _assert_canonical_json_bytes(raw_cap, "invocation manifest")

        _, digest_manifest = render_run_digest(store, ws, cap.manifest)
        digest_mid = digest_manifest["id"].removeprefix("sha256:")
        raw_digest = (store.manifest_dir / f"{digest_mid}.json").read_bytes()
        _assert_canonical_json_bytes(raw_digest, "post-digest invocation manifest")

        # 2. Snapshot manifest.
        snap = snapshot_file(store, ws, "z_last.py")
        snap_id = snap["id"].removeprefix("sha256:")
        raw_snap = (store.manifest_dir / f"{snap_id}.json").read_bytes()
        _assert_canonical_json_bytes(raw_snap, "snapshot manifest")

        # 3. Checkpoint manifest.
        cp_id, _ = create_checkpoint(
            store,
            ws,
            goal="Verify canonical JSON keys",
            decisions=["Keep sorted keys"],
            evidence=[f"run:{digest_mid[:12]}#stdout L1:1 captured"],
            files=["z_last.py", "a_first.py"],
        )
        raw_cp = (store.manifest_dir / f"{cp_id}.json").read_bytes()
        _assert_canonical_json_bytes(raw_cp, "checkpoint manifest")

        # 4. Search result set blob & canonical coordinate ordering.
        search_out = search(store, ws, "repo", ["COORD_MARK"])
        m_blob = re.search(r"result:\s+blob:([0-9a-f]{6,64})", search_out)
        assert m_blob is not None, f"missing search result blob handle:\n{search_out}"
        search_blob_bytes = store.get_blob(m_blob.group(1))
        search_doc = _assert_canonical_json_bytes(search_blob_bytes, "search result blob")
        sites = search_doc["sites"]
        assert len(sites) == 5, sites
        coords = [(s["target"], s["line"], s["col_a"], s["col_b"]) for s in sites]
        assert coords == sorted(coords), f"search coordinates not canonically sorted: {coords}"
        assert [s["target"] for s in sites] == [
            "a_first.py",
            "m_dir/a_sub.py",
            "m_dir/b_sub.py",
            "z_last.py",
            "z_last.py",
        ]
        # Rendered hit headers appear in the same canonical path order.
        rendered_targets = [
            line[:-1]
            for line in search_out.splitlines()
            if line.endswith(".py:")
        ]
        assert rendered_targets == [
            "a_first.py",
            "m_dir/a_sub.py",
            "m_dir/b_sub.py",
            "z_last.py",
        ]

        # 5. Query (`ctx q`) derived JSON blob & sorted file coordinates.
        q_rendered, q_exit = run_query(ws, store, "corpus")
        assert q_exit == 0, q_rendered
        m_qblob = re.search(r"blob:([0-9a-f]{6,64})", q_rendered)
        assert m_qblob is not None, f"ctx q did not mint a derived blob:\n{q_rendered}"
        q_blob_bytes = store.get_blob(m_qblob.group(1))
        q_doc = _assert_canonical_json_bytes(q_blob_bytes, "query result blob")
        q_paths = [row["file"] for row in q_doc["rows"]]
        assert q_paths == sorted(q_paths), f"query corpus rows not sorted: {q_paths}"
        assert "a_first.py" in q_paths and "z_last.py" in q_paths

        # 6. Evidence plan investigation manifest & node blobs.
        _, plan_exit = execute_plan(
            ws,
            store,
            {
                "version": "ctx.plan/v1",
                "objective": {"kind": "locate", "question": "find marks"},
                "steps": [
                    {
                        "id": "find_marks",
                        "op": "code.search",
                        "args": {"pattern": "COORD_MARK"},
                    }
                ],
            },
            tier="mcp",
        )
        assert plan_exit == 0
        row = store.db.execute(
            "SELECT id FROM objects WHERE kind='investigation' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        inv_id = row[0]
        raw_inv = (store.manifest_dir / f"{inv_id}.json").read_bytes()
        inv_doc = _assert_canonical_json_bytes(raw_inv, "investigation manifest")
        node_blob_ref = inv_doc["nodes"]["find_marks"]["blob"]
        assert node_blob_ref
        raw_node_blob = store.get_blob(node_blob_ref.removeprefix("sha256:"))
        _assert_canonical_json_bytes(raw_node_blob, "plan node blob")
        # Content hash of canonical JSON equals manifest id for every manifest checked.
        for mid_hex, raw_bytes in (
            (cap.manifest_id, raw_cap),
            (digest_mid, raw_digest),
            (snap_id, raw_snap),
            (cp_id, raw_cp),
            (inv_id, raw_inv),
        ):
            parsed = json.loads(raw_bytes.decode("utf-8"))
            body = {k: v for k, v in parsed.items() if k != "id"}
            body_bytes = json.dumps(
                body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            assert hashlib.sha256(body_bytes).hexdigest() == mid_hex
    finally:
        store.close()
