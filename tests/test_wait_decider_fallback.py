"""Acceptance A-DEC-2 at the wait level: whatever way the decider fails, a
`ctx job <id> --wait` prints exactly what the same wait prints with the
decider off.

tests/test_decider.py proves `decider.decide` returns None for each failure
category, and tests/test_job_wait.py proves the byte equality for an HTTP
500. This file runs the whole CLI wait for each category the MUST names: an
HTTP error, a timeout, a missing key and a malformed answer. The decider is
a loopback fake endpoint, never the real service; the timeout case holds the
request open on an event the test releases at teardown. No test sleeps a
fixed time to wait for state.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

KEY_ENV = "CTX_PICKER_API_KEY"  # one of the key variables the decider may read
KEY = "wait-fallback-test-key-VALUE-0a1b2c3d"
QUIET = (
    "import time\n"
    "for i in range(1, 6): print(f'step-{i}', flush=True)\n"
    "time.sleep(60)\n"
)


class _Fake:
    """A loopback Decisions endpoint that fails in the way ``mode`` names."""

    def __init__(self, mode: str):
        self.mode = mode
        self.requests: list[dict] = []
        self.release = threading.Event()
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("content-length") or 0))
                fake.requests.append(json.loads(raw))
                if fake.mode == "timeout":
                    fake.release.wait(30)  # held open past the client's deadline
                    status, body = 200, b"{}"
                elif fake.mode == "http":
                    status, body = 500, json.dumps({"error": {"code": "internal"}}).encode()
                else:  # malformed: a missing key and a number out of range
                    status, body = 200, json.dumps({"answers": {"finished": {
                        "type": "noul", "noul": 7, "confidence": 7}}}).encode()
                try:
                    self.send_response(status)
                    self.send_header("content-type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the client gave up (timeout case)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1beta/decisions"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                         daemon=True).start()

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


def _until(pred, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() >= deadline:
            pytest.fail(what)
        time.sleep(0.05)


@pytest.fixture()
def project(tmp_path, monkeypatch, capsys):
    import ctx.config as cfg

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    for name in list(os.environ):
        if name.startswith(("CTX_DECIDER_", "CTX_PICKER_")) or name == "CTX_JOB_WAIT_SLICE_S":
            monkeypatch.delenv(name, raising=False)
    home = tmp_path / "account-home"
    home.mkdir()
    monkeypatch.setattr(cfg, "account_home", lambda: str(home))
    root = tmp_path / "proj"
    root.mkdir()
    (root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "."], cwd=root, check=True)
    jobs: list[str] = []
    yield root, home, jobs
    from ctx.jobs import JobError, kill_job
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(str(root))
    store = Store(ws.workspace_id)
    try:
        for jid in jobs:
            try:
                kill_job(ws, store, jid)
            except JobError:
                pass
    finally:
        store.close()


def _ctx(capsys, root: Path, *args: str) -> tuple[int, str, str]:
    from ctx.cli import main

    capsys.readouterr()
    rc = main(["--workspace", str(root), *args])
    got = capsys.readouterr()
    return rc, got.out, got.err


def _jobdir(root: Path, jid: str) -> Path:
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    store = Store(resolve_workspace(str(root)).workspace_id)
    try:
        return store.audit_dir / "jobs" / jid
    finally:
        store.close()


@pytest.mark.parametrize("case, category", [
    ("http", "http 500"),
    ("timeout", "timeout"),
    ("missing-key", "missing key"),
    ("malformed", "malformed answer"),
])
def test_every_decider_failure_gives_the_bytes_of_a_decider_off_wait(
        project, capsys, monkeypatch, case, category):
    from ctx import jobs
    from ctx.decider import read_ledger
    from ctx.workspace import resolve_workspace

    root, home, started = project
    monkeypatch.setattr(jobs, "_status_now", lambda: 2_000_000_000.0)
    fake = _Fake("timeout" if case == "timeout" else
                 "http" if case == "http" else "malformed")
    try:
        rc, out, err = _ctx(capsys, root, "run", "--bg", "--", sys.executable, "-u", "-c", QUIET)
        assert rc == 0, err
        jid = re.search(r"job:([0-9a-f]{12})", out).group(1)
        started.append(jid)
        jobdir = _jobdir(root, jid)
        _until(lambda: (jobdir / "stdout").exists()
               and "step-5" in (jobdir / "stdout").read_text(errors="replace"),
               20, "the job never printed its lines")

        conf = home / ".config" / "ctx" / "config.toml"
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text(f'[decider]\nmode = "on"\nendpoint = "{fake.url}"\n'
                        f'api_key_env = "{KEY_ENV}"\ntimeout_ms = 300\n', encoding="utf-8")
        conf.chmod(0o600)
        if case != "missing-key":
            monkeypatch.setenv(KEY_ENV, KEY)

        failing = _ctx(capsys, root, "job", jid, "--wait", "--timeout", "1.5")
        assert failing[0] == 124, failing
        assert len(fake.requests) == (0 if case == "missing-key" else 1)
        ledger = read_ledger(resolve_workspace(str(root)))
        assert [r.get("error") for r in ledger] == [category]
        failures = [json.loads(x) for x in
                    (root / ".ctx-session-reads" / "guard-failures.jsonl").read_text().splitlines()]
        assert [f["detail"] for f in failures if f.get("op") == "job-wait"] == [category]

        (jobdir / "waitstate.json").unlink()  # the same starting point, the decider off
        conf.unlink()
        monkeypatch.delenv(KEY_ENV, raising=False)
        off = _ctx(capsys, root, "job", jid, "--wait", "--timeout", "1.5")
        assert failing == off
        assert "step-5" in off[1] and KEY not in off[1] + off[2]
        assert len(fake.requests) == (0 if case == "missing-key" else 1)
    finally:
        fake.close()
