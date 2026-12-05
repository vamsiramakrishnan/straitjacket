"""api_contracts names it when the git file listing degrades to a directory walk
(the sibling of Workspace.list_files_degraded), instead of falling back silently."""

from __future__ import annotations

from ctx import safegit

_SERVER = "@app.get('/v1/ping')\ndef ping(): pass\n"


def _scan(path):
    from ctx.api_contracts import format_contracts_report, scan_contracts
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(str(path))
    payload = scan_contracts(ws, include_aliases=False)
    return ws, payload, format_contracts_report(payload)


def test_normal_git_repo_has_no_degradation_note(git_workspace):
    (git_workspace / "app.py").write_text(_SERVER, encoding="utf-8")
    ws, payload, report = _scan(git_workspace)
    assert ws.git is not None
    assert all("degraded" not in repo for repo in payload["repos"])
    assert "degraded" not in report
    assert "/v1/ping" in report


def test_refused_git_is_named_in_payload_and_report(git_workspace, monkeypatch, tmp_path):
    (git_workspace / "app.py").write_text(_SERVER, encoding="utf-8")
    monkeypatch.setenv("CTX_GIT", str(tmp_path / "nonexistent"))
    _ws, payload, report = _scan(git_workspace)
    assert [r["degraded"] for r in payload["repos"]] == ["git_missing"]
    assert "degraded: gitproj" in report and "git_missing" in report
    assert "/v1/ping" in report  # still scanned, via the walk


def test_nonzero_git_exit_is_named_git_failed(git_workspace, monkeypatch):
    (git_workspace / "app.py").write_text(_SERVER, encoding="utf-8")

    class _Out:
        returncode = 128
        stdout = b""

    monkeypatch.setattr(safegit, "run", lambda *a, **k: _Out())
    _ws, payload, report = _scan(git_workspace)
    assert [r["degraded"] for r in payload["repos"]] == ["git_failed"]
    assert "git_failed" in report


def test_non_git_directory_is_not_a_degradation(tmp_path):
    root = tmp_path / "plain"
    root.mkdir()
    (root / "app.py").write_text(_SERVER, encoding="utf-8")
    ws, payload, report = _scan(root)
    assert ws.git is None
    assert all("degraded" not in repo for repo in payload["repos"])
    assert "degraded" not in report
