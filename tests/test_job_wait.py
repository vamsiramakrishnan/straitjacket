"""Acceptance: the cache-aware wait (`ctx job <id> --wait` and its wake
flags) and `ctx run --bg-after T --passthrough` fidelity.

A wait returns at the first of: the job ended (its digest, the exit code
`ctx job` always gave a finished job), an early wake on output NEW since the
previous wait (a prompt, a ready line, --match, --stall, the decider; exit
0 with a compact status), or the bound (--timeout, else [jobs]
wait_slice_s; exit 124 with a compact status). Every job here is a real
`ctx run --bg` of a tiny Python script; a script that must change behaviour
mid-test waits for a trigger file the test creates. The decider is a
loopback fake endpoint, never the real service. No test sleeps a fixed time
to wait for state: each polls with a deadline.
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
KEY = "job-wait-test-key-VALUE-9f8e7d6c5b4a"
SECRET = "ghp_" + "Q7" * 18  # a GitHub token shape the redaction knows


# ------------------------------------------------------------------ fixtures
@pytest.fixture()
def env(tmp_path, monkeypatch, capsys):
    """A git workspace with its own store, an account home with no decider
    file, no decider / job-slice variable from outside, and every job the
    test started killed at the end."""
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
    e = _Env(root, home, tmp_path, capsys, monkeypatch)
    yield e
    e.cleanup()


class _Env:
    def __init__(self, root: Path, home: Path, tmp: Path, capsys, monkeypatch):
        self.root, self.home, self.tmp = root, home, tmp
        self.capsys, self.mp = capsys, monkeypatch
        self.jobs: list[str] = []

    # -- the CLI, in process
    def ctx(self, *args: str) -> tuple[int, str, str]:
        from ctx.cli import main

        self.capsys.readouterr()
        rc = main(["--workspace", str(self.root), *args])
        got = self.capsys.readouterr()
        return rc, got.out, got.err

    def ws(self):
        from ctx.workspace import resolve_workspace

        return resolve_workspace(str(self.root))

    def store(self):
        from ctx.store import Store

        return Store(self.ws().workspace_id)

    def jobdir(self, jid: str) -> Path:
        store = self.store()
        try:
            return store.audit_dir / "jobs" / jid
        finally:
            store.close()

    # -- jobs
    def start(self, script: str) -> str:
        """`ctx run --bg` of ``python -u -c script``; returns the job id."""
        rc, out, err = self.ctx("run", "--bg", "--", sys.executable, "-u", "-c", script)
        assert rc == 0, err
        m = re.search(r"job:([0-9a-f]{12})", out)
        assert m, out
        self.jobs.append(m.group(1))
        return m.group(1)

    def spool_has(self, jid: str, text: str, stream: str = "stdout", timeout: float = 20) -> None:
        path = self.jobdir(jid) / stream
        _until(lambda: path.exists() and text in path.read_text(errors="replace"), timeout,
               f"{text!r} never reached {stream} of job {jid}")

    def trigger(self, name: str = "go") -> Path:
        return self.tmp / name

    def cleanup(self) -> None:
        from ctx.jobs import JobError, kill_job

        ws = self.ws()
        store = self.store()
        try:
            for jid in self.jobs:
                try:
                    kill_job(ws, store, jid)
                except JobError:
                    pass
        finally:
            store.close()

    # -- the decider's account-home file
    def decider(self, url: str, mode: str = "on", extra: str = "") -> None:
        f = self.home / ".config" / "ctx" / "config.toml"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'[decider]\nmode = "{mode}"\nendpoint = "{url}"\n'
                     f'api_key_env = "{KEY_ENV}"\nmin_interval_s = 5\n{extra}',
                     encoding="utf-8")
        f.chmod(0o600)
        self.mp.setenv(KEY_ENV, KEY)

    def decider_off(self) -> None:
        f = self.home / ".config" / "ctx" / "config.toml"
        if f.exists():
            f.unlink()


def _until(pred, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() >= deadline:
            pytest.fail(what)
        time.sleep(0.05)


def _wait_for_trigger(path: Path) -> str:
    """Script text: block until ``path`` exists (the test creates it)."""
    return f"while not os.path.exists({str(path)!r}): time.sleep(0.05)\n"


class _Fake:
    """A loopback Decisions endpoint: noul answers from ``p`` (by question
    key), or ``status`` with an error body; requests are captured."""

    def __init__(self):
        self.requests: list[dict] = []
        self.p = {"finished": 0.1, "attention": 0.1, "until": 0.1}
        self.status = 200
        #: optional: the request doc -> answers by key (a content-sensitive endpoint)
        self.judge = None
        #: optional: an Event every response waits on (a slow endpoint)
        self.hold: threading.Event | None = None
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("content-length") or 0))
                doc = json.loads(raw)
                fake.requests.append({"headers": {k.lower(): v for k, v in self.headers.items()},
                                      "doc": doc})
                if fake.hold is not None:
                    fake.hold.wait(30)
                ps = fake.judge(doc) if fake.judge is not None else fake.p
                if fake.status != 200:
                    body = json.dumps({"error": {"code": "internal"}}).encode()
                else:
                    answers = {}
                    for qid in doc["questions"]:
                        p = ps.get(qid, 0.1)
                        answers[qid] = {"type": "noul", "noul": p, "confidence": max(p, 1 - p)}
                    body = json.dumps({"answers": answers, "usage": {
                        "total_input_tokens": 50, "total_output_tokens": 0,
                        "total_tokens": 50}}).encode()
                self.send_response(fake.status)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1beta/decisions"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                         daemon=True).start()

    def close(self):
        if self.hold is not None:
            self.hold.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def fake():
    f = _Fake()
    yield f
    f.close()


QUIET_LINES = (
    "import os, time\n"
    "for i in range(1, 6): print(f'step-{i}')\n"
    "time.sleep(30)\n"
)


def _header(out: str) -> str:
    return out.splitlines()[0]


# ------------------------------------------------------------------ the rules
@pytest.mark.parametrize("line", [
    "Server listening on http://127.0.0.1:8000",
    "listening at port 3000",
    "Server is running on port 4000",
    "server started",
    "  VITE v5.0.0  ready in 312 ms",
    "webpack compiled successfully",
    "Watching for file changes with StatReloader",
    "INFO: Uvicorn running on http://127.0.0.1:8000 (Press CTRL+C to quit)",
])
def test_ready_lines(line):
    from ctx.jobs import looks_ready

    assert looks_ready(line)


@pytest.mark.parametrize("line", [
    "not listening on port 80",
    "Error: listening on :3000 failed (EADDRINUSE)",
    "the server failed to start",
    "server stopped",
    "ready in time for the release",
    "watching changes",
    "compiled with 2 errors",
    "the listener on port 80",
    "no longer watching for changes",
    "PASSED tests/test_server.py::test_listening",
])
def test_near_miss_lines_are_not_ready(line):
    from ctx.jobs import looks_ready

    assert not looks_ready(line)


@pytest.mark.parametrize("line", [
    "Overwrite existing file? [y/N] ",
    "Proceed (y/n)",
    "Delete everything [yes/no]",
    "Password: ",
    "[sudo] password for dev: ",
    "Enter passphrase for key '/home/dev/.ssh/id_ed25519': ",
    "Do you want to continue?",
    "Press ENTER to continue",
    "press any key",
    "Which environment? ",
])
def test_prompt_lines(line):
    from ctx.jobs import looks_like_prompt

    assert looks_like_prompt(line)


@pytest.mark.parametrize("line", [
    "progress 45%",
    "Downloading 12/40",
    "why?",
    "status: ok",
    "",
])
def test_non_prompt_partial_lines(line):
    from ctx.jobs import looks_like_prompt

    assert not looks_like_prompt(line)


# ------------------------------------------------------------------ the bound
def test_bound_returns_124_with_a_compact_status_and_new_line_counts(env, monkeypatch):
    jid = env.start(
        "import os, time\n"
        "for i in range(1, 6): print(f'step-{i}')\n"
        f"print('token {SECRET}')\n"
        "time.sleep(30)\n"
    )
    env.spool_has(jid, "token ")
    jobdir = env.jobdir(jid)
    # The child can print before its supervisor records it as running (a
    # loaded machine): snapshot meta.json only after that last write.
    _until(lambda: json.loads((jobdir / "meta.json").read_text()).get("state") == "running",
           20, f"job {jid} never recorded as running")
    meta_before = (jobdir / "meta.json").read_bytes()
    t0 = time.monotonic()
    rc, out, err = env.ctx("job", jid, "--wait", "--timeout", "1")
    assert rc == 124, err
    assert time.monotonic() - t0 < 10
    lines = out.splitlines()
    assert re.fullmatch(
        rf"\[ctx job:{jid} running · waited 1s \(--timeout\) · runtime \d+s · "
        r"stdout 6 lines \(\+6\) · stderr 0 lines \(\+0\)\]", lines[0]), lines[0]
    assert lines[1] == "no completion, prompt or ready line in the new output"
    assert lines[2:5] == ["  step-4", "  step-5", lines[4]]
    assert lines[4].startswith("  token ") and SECRET not in out  # redacted
    assert "step-3" not in out  # at most 3 new lines on a bound
    assert lines[5:] == [
        "next:",
        (f"  ctx job {jid} --wait     # wait again: returns when done or needing attention, "
         "at most 240s"),
        f"  ctx job {jid} --tail 40  # read the live tail",
        f"  ctx job {jid} --kill     # stop it; finalize what spooled",
    ]
    assert len(out.encode()) <= 900
    # meta.json stays the supervisor's; the wait wrote its own file
    assert (jobdir / "meta.json").read_bytes() == meta_before
    state = json.loads((jobdir / "waitstate.json").read_text())
    assert state["schema"] == "ctx.job-wait/v1"
    assert state["stdout"]["lines"] == 6 and state["stdout"]["shown"] == 6
    assert state["stdout"]["offset"] == state["stdout"]["size"] == (jobdir / "stdout").stat().st_size
    assert not [p for p in jobdir.iterdir() if p.name.startswith(".tmp-")]  # atomic

    # the next wait sees nothing new: +0 and no lines
    rc, out2, _ = env.ctx("job", jid, "--wait", "--timeout", "1")
    assert rc == 124
    assert "stdout 6 lines (+0)" in _header(out2)
    assert "step-" not in out2

    # deterministic for fixed meta, spool, waitstate and clock
    from ctx import jobs

    monkeypatch.setattr(jobs, "_status_now", lambda: 2_000_000_000.0)
    (jobdir / "waitstate.json").unlink()
    a = env.ctx("job", jid, "--wait", "--timeout", "1")[1]
    (jobdir / "waitstate.json").unlink()
    b = env.ctx("job", jid, "--wait", "--timeout", "1")[1]
    assert a == b and "(+6)" in _header(a)


def test_without_timeout_the_wait_returns_at_the_slice(env, monkeypatch):
    """The slice is [jobs] wait_slice_s (240 s by default). Its floor (30 s)
    is lowered here so a 1 s slice can be observed in a test."""
    import ctx.config as cfg

    monkeypatch.setattr(cfg, "MIN_WAIT_SLICE_S", 1)
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "1")
    jid = env.start(QUIET_LINES)
    env.spool_has(jid, "step-5")
    rc, out, _ = env.ctx("job", jid, "--wait")
    assert rc == 124
    assert " · waited 1s (cache-aware slice) · " in _header(out)
    assert out.endswith("--wait     # wait again: returns when done or needing attention, "
                        f"at most 1s\n  ctx job {jid} --tail 40  # read the live tail\n"
                        f"  ctx job {jid} --kill     # stop it; finalize what spooled\n")


def test_wait_slice_zero_restores_the_unbounded_wait(env, monkeypatch):
    import ctx.config as cfg

    go = env.trigger()
    script = ("import os, time\nprint('waiting', flush=True)\n" + _wait_for_trigger(go)
              + "time.sleep(2.0)\nprint('finished-marker')\n")
    monkeypatch.setattr(cfg, "MIN_WAIT_SLICE_S", 1)
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "1")
    jid = env.start(script)
    env.spool_has(jid, "waiting")
    rc, out, _ = env.ctx("job", jid, "--wait")
    assert rc == 124 and "waited 1s (cache-aware slice)" in out
    # slice 0: no bound; the same wait now outlasts 1 s and ends with the job
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "0")
    go.write_text("")
    t0 = time.monotonic()
    rc, out, _ = env.ctx("job", jid, "--wait")
    assert rc == 0
    assert time.monotonic() - t0 >= 1.5
    assert f"[ctx job:{jid} finalized → run:" in out and "finished-marker" in out


# ------------------------------------------------------------------ done
def test_done_returns_the_digest_and_the_exit_code_ctx_job_gives(env):
    jid_ok = env.start("import time\nprint('phase-a')\ntime.sleep(0.5)\nprint('phase-ok')\n")
    rc, out, _ = env.ctx("job", jid_ok, "--wait", "--timeout", "30")
    assert rc == 0
    assert out.startswith(f"[ctx job:{jid_ok} finalized → run:") and "phase-ok" in out
    # a later `ctx job <id>` replays the same digest
    assert env.ctx("job", jid_ok) == (0, out, "")

    jid_bad = env.start("import sys, time\nprint('phase-b')\ntime.sleep(0.5)\nsys.exit(5)\n")
    rc, out, _ = env.ctx("job", jid_bad, "--wait", "--timeout", "30")
    assert rc == 3  # the job failed: the code `ctx job` has always given it
    assert f"[ctx job:{jid_bad} finalized → run:" in out and "phase-b" in out
    assert not (env.jobdir(jid_bad) / "waitstate.json").exists()


# ------------------------------------------------------------------ early wakes
def test_a_ready_line_wakes_and_a_near_miss_does_not(env):
    go = env.trigger()
    jid = env.start(
        "import os, time\n"
        "print('not listening on port 80')\n"
        "print('the server failed to start, retrying')\n"
        "print('ready in time')\n"
        + _wait_for_trigger(go)
        + "print('compiling')\n"
        "print('Server listening on http://127.0.0.1:8000')\n"
        "time.sleep(30)\n"
    )
    env.spool_has(jid, "ready in time")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "1.5")
    assert rc == 124, out  # three near misses, no wake
    go.write_text("")
    env.spool_has(jid, "Server listening")
    t0 = time.monotonic()
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "20")
    assert rc == 0, out
    assert time.monotonic() - t0 < 10
    lines = out.splitlines()
    assert " · woke: ready · " in lines[0] and "stdout 5 lines (+2)" in lines[0]
    assert lines[1] == "ready: stdout line 5 matched a server-ready pattern"
    assert lines[2:4] == ["  compiling", "  Server listening on http://127.0.0.1:8000"]
    assert lines[4] == "next:"


def test_output_a_previous_wait_reported_never_wakes_the_next(env):
    jid = env.start("import time\nprint('Server listening on :8000')\ntime.sleep(30)\n")
    env.spool_has(jid, "listening")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "20")
    assert rc == 0 and "woke: ready" in out
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "1")
    assert rc == 124 and "(+0)" in _header(out)
    rc, out, _ = env.ctx("job", jid, "--match", "listening", "--timeout", "1")
    assert rc == 124, out  # already reported: not new to this wait
    assert out.splitlines()[1] == "no completion, prompt, ready line or match in the new output"


def test_a_prompt_line_plus_quiet_wakes_input_and_a_plain_partial_does_not(env):
    go = env.trigger()
    jid = env.start(
        "import os, sys, time\n"
        "sys.stdout.write('progress 45%'); sys.stdout.flush()\n"
        + _wait_for_trigger(go)
        + "sys.stdout.write('\\nOverwrite existing file? [y/N] '); sys.stdout.flush()\n"
        "time.sleep(30)\n"
    )
    env.spool_has(jid, "progress 45%")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "3.5")
    assert rc == 124, out  # quiet for 2 s+, but not a prompt
    go.write_text("")
    env.spool_has(jid, "[y/N]")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "20")
    assert rc == 0, out
    lines = out.splitlines()
    assert " · woke: input · " in lines[0]
    assert lines[1] == "input: the last line looks like a prompt"
    assert "  Overwrite existing file? [y/N] " in lines
    # reported: the same prompt does not wake the next wait
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "3")
    assert rc == 124, out


def test_match_wakes_and_a_bad_regex_exits_2(env):
    jid = env.start(
        "import time\nprint('build 1/3')\nprint('build 2/3')\n"
        "print('artifact: dist/app-1.2.3.tar.gz')\ntime.sleep(30)\n"
    )
    env.spool_has(jid, "artifact:")
    t0 = time.monotonic()
    rc, out, err = env.ctx("job", jid, "--match", "(", "--timeout", "20")
    assert rc == 2 and "--match is not a valid regular expression" in err and out == ""
    assert time.monotonic() - t0 < 5
    assert not (env.jobdir(jid) / "waitstate.json").exists()  # nothing was waited on
    rc, out, _ = env.ctx("job", jid, "--match", r"artifact: \S+\.tar\.gz", "--timeout", "20")
    assert rc == 0, out  # --match implies --wait
    lines = out.splitlines()
    assert " · woke: match · " in lines[0]
    assert lines[1] == r"match: /artifact: \S+\.tar\.gz/ at stdout line 3"


def test_stall_wakes_on_silence_and_not_while_output_flows(env):
    chatty = env.start(
        "import time\nfor i in range(200):\n    print(f'tick {i}'); time.sleep(0.1)\n"
    )
    env.spool_has(chatty, "tick 1")
    rc, out, _ = env.ctx("job", chatty, "--stall", "1.5", "--timeout", "3")
    assert rc == 124, out
    assert out.splitlines()[1] == (
        "no completion, prompt or ready line in the new output, "
        "and no 1.5s without output")

    quiet = env.start("import time\nprint('tick')\ntime.sleep(30)\n")
    env.spool_has(quiet, "tick")
    t0 = time.monotonic()
    rc, out, _ = env.ctx("job", quiet, "--stall", "1", "--timeout", "20")
    assert rc == 0, out
    assert time.monotonic() - t0 < 10
    assert " · woke: stall · " in _header(out)
    assert out.splitlines()[1] == "stall: no new output for 1s"


def test_done_only_ignores_ready_and_input(env):
    jid = env.start(
        "import sys, time\nprint('Server listening on :9000')\n"
        "sys.stdout.write('Continue? [y/N] '); sys.stdout.flush()\ntime.sleep(30)\n"
    )
    env.spool_has(jid, "[y/N]")
    rc, out, _ = env.ctx("job", jid, "--done-only", "--timeout", "3.5")
    assert rc == 124, out  # --done-only implies --wait, and wakes on neither
    assert out.splitlines()[1] == "no completion in the new output"


def test_until_with_the_decider_off_or_in_shadow_exits_2_before_waiting(env, fake):
    jid = env.start("import time\nprint('migrating')\ntime.sleep(30)\n")
    for setup, word in ((env.decider_off, "off"),
                        (lambda: env.decider(fake.url, mode="shadow"), "in shadow mode")):
        setup()
        t0 = time.monotonic()
        rc, out, err = env.ctx("job", jid, "--until", "the migrations finished", "--timeout", "20")
        assert rc == 2 and out == ""
        assert time.monotonic() - t0 < 5
        assert f"the decider, which is {word}" in err
        assert '[decider] mode = "on"' in err and "--match REGEX" in err
    assert fake.requests == []
    assert not (env.jobdir(jid) / "waitstate.json").exists()


# ------------------------------------------------------------------ the decider
def _ledger(env) -> list[dict]:
    from ctx.decider import read_ledger

    return read_ledger(env.ws())


def test_decider_attention_at_the_threshold_wakes(env, fake):
    env.decider(fake.url)
    fake.p["attention"] = 0.95
    jid = env.start("import time\nprint('FATAL: disk full, retrying in a loop')\ntime.sleep(30)\n")
    env.spool_has(jid, "FATAL")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "20")
    assert rc == 0, out
    assert " · woke: attention · " in _header(out)
    assert out.splitlines()[1] == "decider: needs attention (p=0.95)"
    assert len(fake.requests) == 1
    req = fake.requests[0]
    assert set(req["doc"]) == {"model", "input", "questions"}  # no system_instruction
    assert set(req["doc"]["questions"]) == {"finished", "attention"}
    assert req["headers"]["x-goog-api-key"] == KEY
    assert KEY not in json.dumps(req["doc"])
    assert "<untrusted_output>" in req["doc"]["input"] and "FATAL: disk full" in req["doc"]["input"]
    assert "<untrusted_command>" in req["doc"]["input"]
    rec = _ledger(env)[-1]
    assert rec["op"] == "job-wait" and rec["acted"] is True and rec["mode"] == "on"
    assert "FATAL" not in json.dumps(_ledger(env))  # hashes, never text


def test_decider_below_the_threshold_does_not_wake(env, fake):
    env.decider(fake.url)
    fake.p["attention"] = 0.5
    jid = env.start(QUIET_LINES)
    env.spool_has(jid, "step-5")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "2")
    assert rc == 124, out
    assert len(fake.requests) == 1


def test_no_new_output_means_no_request(env, fake):
    jid = env.start(QUIET_LINES)
    env.spool_has(jid, "step-5")
    rc, _, _ = env.ctx("job", jid, "--wait", "--timeout", "1")  # decider off: consumes it
    assert rc == 124
    env.decider(fake.url)
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "2")
    assert rc == 124, out
    assert fake.requests == []


def test_the_min_interval_holds_within_and_across_waits(env, fake):
    env.decider(fake.url)  # min_interval_s = 5, the floor
    jid = env.start("import time\nfor i in range(400):\n    print(f'line {i}'); time.sleep(0.1)\n")
    env.spool_has(jid, "line 1")
    rc, _, _ = env.ctx("job", jid, "--wait", "--timeout", "3")
    assert rc == 124
    assert len(fake.requests) == 1  # new output at every scan, one request
    rc, _, _ = env.ctx("job", jid, "--wait", "--timeout", "1.5")
    assert rc == 124
    assert len(fake.requests) == 1  # the interval counts across waits on this job


def test_shadow_asks_and_records_but_never_wakes(env, fake):
    env.decider(fake.url, mode="shadow")
    fake.p.update(attention=0.99, finished=0.99)
    jid = env.start("import time\nprint('ERROR: everything is on fire')\ntime.sleep(30)\n")
    env.spool_has(jid, "ERROR")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "2")
    assert rc == 124, out
    assert len(fake.requests) == 1
    rec = _ledger(env)[-1]
    assert rec["mode"] == "shadow" and rec["acted"] is False
    assert rec["answers"]["attention"]["p"] == 0.99


def test_until_wakes_when_the_decider_judges_the_condition_met(env, fake):
    env.decider(fake.url)
    fake.p["until"] = 0.9
    jid = env.start("import time\nprint('migrations applied: 12 of 12')\ntime.sleep(30)\n")
    env.spool_has(jid, "migrations")
    rc, out, _ = env.ctx("job", jid, "--until", "the migrations finished", "--done-only",
                         "--timeout", "20")
    assert rc == 0, out
    assert " · woke: until · " in _header(out)
    assert out.splitlines()[1] == "until: the decider judged the condition met (p=0.90)"
    qs = fake.requests[0]["doc"]["questions"]
    assert set(qs) == {"until"}  # --done-only: only the question asked for
    assert "<untrusted_condition>the migrations finished</untrusted_condition>" in (
        qs["until"]["instructions"])


def test_a_failing_decider_gives_the_bytes_of_a_decider_off_wait(env, fake, monkeypatch):
    from ctx import jobs

    monkeypatch.setattr(jobs, "_status_now", lambda: 2_000_000_000.0)
    jid = env.start(QUIET_LINES)
    env.spool_has(jid, "step-5")
    state = env.jobdir(jid) / "waitstate.json"

    env.decider(fake.url)
    fake.status = 500
    fake.p["attention"] = 0.99  # never read: the endpoint fails
    failing = env.ctx("job", jid, "--wait", "--timeout", "1.5")
    assert len(fake.requests) == 1
    assert _ledger(env)[-1]["error"] == "http 500"

    state.unlink()  # the same starting point, the decider off
    env.decider_off()
    off = env.ctx("job", jid, "--wait", "--timeout", "1.5")
    assert failing == off and off[0] == 124
    assert len(fake.requests) == 1


def test_a_failure_stops_asking_for_the_rest_of_that_wait(env, fake):
    env.decider(fake.url)  # min_interval_s = 5
    fake.status = 500
    jid = env.start("import time\nfor i in range(600):\n    print(f'line {i}'); time.sleep(0.1)\n")
    env.spool_has(jid, "line 1")
    rc, _, _ = env.ctx("job", jid, "--wait", "--timeout", "6")
    assert rc == 124
    assert len(fake.requests) == 1  # a healthy endpoint is asked twice in 6 s (below)
    failures = [json.loads(x) for x in
                (env.root / ".ctx-session-reads" / "guard-failures.jsonl").read_text().splitlines()]
    assert [f["detail"] for f in failures if f["stage"] == "decider"] == ["http 500"]

    fake.status = 200
    rc, _, _ = env.ctx("job", jid, "--wait", "--timeout", "8")
    assert rc == 124
    assert len(fake.requests) == 3  # at the start, then once the 5 s interval passed


# ------------------------------------------------------------------ next: lines
def test_handoff_and_status_name_what_wait_does(env, monkeypatch):
    _, out, _ = env.ctx("run", "--bg", "--", sys.executable, "-c", "import time; time.sleep(30)")
    jid = re.search(r"job:([0-9a-f]{12})", out).group(1)
    env.jobs.append(jid)
    hint = "--wait     # returns when done or needing attention, at most 240s per call"
    assert hint in out
    assert hint in env.ctx("job", jid)[1]
    monkeypatch.setenv("CTX_JOB_WAIT_SLICE_S", "0")
    status = env.ctx("job", jid)[1]
    assert "--wait     # returns when done or needing attention\n" in status


# ------------------------------------------------------------------ A-DET-1
def test_waits_never_reach_the_manifest_or_the_digest(env):
    go = env.trigger()
    script = ("import os, time\nprint('Server listening on :7000', flush=True)\n"
              + _wait_for_trigger(go) + "print('bye')\n")
    waited = env.start(script)
    env.spool_has(waited, "listening")
    assert env.ctx("job", waited, "--wait", "--timeout", "20")[0] == 0  # woke: ready
    assert env.ctx("job", waited, "--wait", "--timeout", "1")[0] == 124
    go.write_text("")
    rc, out_waited, _ = env.ctx("job", waited, "--wait", "--timeout", "30")
    assert rc == 0
    plain = env.start(script)
    rc, out_plain, _ = env.ctx("job", plain, "--done-only", "--timeout", "30")
    assert rc == 0
    run_ids = [re.search(r"run:([0-9a-f]+)", o).group(1) for o in (out_waited, out_plain)]
    assert run_ids[0] == run_ids[1]
    assert out_waited.replace(waited, plain) == out_plain


# ------------------------------------------------------------------ --bg-after --passthrough
@pytest.mark.parametrize("form", ["argv", "shell"])
@pytest.mark.parametrize("code", [0, 4])
def test_bg_after_passthrough_prints_what_a_foreground_passthrough_prints(env, form, code):
    body = f"import sys; print('alpha'); print('beta', file=sys.stderr); sys.exit({code})"
    if form == "argv":
        cmd = ["--", sys.executable, "-c", body]
    else:
        cmd = ["--shell", "--", f"{sys.executable} -c \"{body}\""]
    fg = env.ctx("run", "--passthrough", *cmd)
    bg = env.ctx("run", "--bg-after", "30", "--passthrough", *cmd)
    assert fg[0] == code
    assert bg == fg
    assert fg[1].startswith("alpha\n") and re.search(r"\[ctx run:[0-9a-f]+ · exit \d+\]\n$", fg[1])


# ------------------------------------------------------------ review fixes (1.9.0)
def _start_file(env, script: str) -> str:
    """Like env.start, but the script is a file outside the workspace, so the
    job's command (which the decider's framing quotes) holds none of it."""
    path = env.tmp / f"job-{len(env.jobs)}.py"
    path.write_text(script, encoding="utf-8")
    rc, out, err = env.ctx("run", "--bg", "--", sys.executable, "-u", str(path))
    assert rc == 0, err
    jid = re.search(r"job:([0-9a-f]{12})", out).group(1)
    env.jobs.append(jid)
    return jid


def _sent_output(req: dict) -> str:
    return req["doc"]["input"].split("<untrusted_output>")[-1]


def _forget_decider_interval(env, jid: str) -> None:
    """Let the next wait ask the decider at once (the interval across waits
    is pinned by test_the_min_interval_holds_within_and_across_waits)."""
    path = env.jobdir(jid) / "waitstate.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["deciderAt"] = None
    path.write_text(json.dumps(doc), encoding="utf-8")


def test_a_scan_that_falls_behind_reports_only_what_it_read(env, monkeypatch):
    """A-WAIT-2: each scan reads at most _SCAN_MAX_BYTES. A wait that ends
    while the scan is behind counts, shows and records only what its rules
    read, and says so; the next wait wakes on a ready line the first one
    never read, and never on one it reported."""
    from ctx import jobs

    monkeypatch.setattr(jobs, "_SCAN_MAX_BYTES", 2048)
    script = ("import time\n"
              "for i in range(3000): print(f'compiling module {i:06d} ' + 'x' * 20)\n"
              "print('Server listening on http://127.0.0.1:8000', flush=True)\n"
              "time.sleep(60)\n")
    jid = env.start(script)
    env.spool_has(jid, "Server listening")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "0.2")
    assert rc == 124, out
    assert "Server listening" not in out
    lines = out.splitlines()
    assert lines[1] == "no completion, prompt or ready line in the new output"
    assert re.fullmatch(r"behind: [\d.]+ KiB of new stdout not read yet; the next wait reads on "
                        r"from there", lines[2]), lines[2]
    state = json.loads((env.jobdir(jid) / "waitstate.json").read_text(encoding="utf-8"))
    st = state["stdout"]
    assert st["size"] == st["offset"] < (env.jobdir(jid) / "stdout").stat().st_size
    reported = int(re.search(r"stdout (\d+) lines \(\+\1\)", lines[0]).group(1))
    assert reported == st["shown"] == st["lines"] < 3000
    # The shown tail ends at the last line the rules read.
    assert lines[-5] == f"  compiling module {reported - 1:06d} " + "x" * 20

    monkeypatch.setattr(jobs, "_SCAN_MAX_BYTES", 256 * 1024)
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "20")
    assert rc == 0, out
    assert out.splitlines()[1] == "ready: stdout line 3001 matched a server-ready pattern"
    assert f"stdout 3001 lines (+{3001 - reported})" in _header(out)
    assert "  Server listening on http://127.0.0.1:8000" in out.splitlines()
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "1")
    assert rc == 124 and "behind:" not in out  # reported once, never again


def test_the_decider_is_never_sent_an_unterminated_line_a_wait_reported(env, fake):
    """A-WAIT-2: a prompt with no newline that one wait reported is not in a
    later wait's decider input, so it cannot wake that wait again, however
    much other output flows."""
    env.decider(fake.url)
    fake.judge = lambda doc: {"attention": 0.95 if "passphrase" in _sent_output(
        {"doc": doc}) else 0.05}
    jid = env.start("import sys, time\nsys.stdout.write('Enter passphrase for key: ')\n"
                    "sys.stdout.flush()\nfor i in range(600):\n"
                    "    print(f'heartbeat {i}', file=sys.stderr, flush=True); time.sleep(0.1)\n")
    env.spool_has(jid, "heartbeat 2", "stderr")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "20")
    assert rc == 0 and " · woke: attention · " in _header(out), out
    assert "passphrase" in _sent_output(fake.requests[0])
    for _ in range(2):
        _forget_decider_interval(env, jid)
        n = len(fake.requests)
        rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "1.5")
        assert rc == 124, out  # stderr flowed, the old prompt did not wake it
        assert len(fake.requests) == n + 1
        sent = _sent_output(fake.requests[-1])
        assert "passphrase" not in sent and "heartbeat" in sent


def _key_lines() -> list[str]:
    import base64
    import hashlib

    return [base64.b64encode(hashlib.sha512(str(i).encode()).digest()).decode()[:64]
            for i in range(24)]


_KEY_SCRIPT = (
    "import base64, hashlib, os, time\n"
    "lines = [base64.b64encode(hashlib.sha512(str(i).encode()).digest()).decode()[:64]"
    " for i in range(24)]\n"
    "print('-----BEGIN RSA PRIVATE KEY-----'); print(lines[0], flush=True)\n"
)


def test_a_private_key_split_across_two_waits_is_never_sent_or_shown(env, fake):
    """The first wait reports the BEGIN line; the key's body arrives before
    the second. Its decider input and its status are redacted with the
    output before them as context, so no body line leaves or is shown."""
    env.decider(fake.url)
    go = env.trigger()
    jid = _start_file(env, _KEY_SCRIPT + _wait_for_trigger(go)
                      + "for ln in lines[1:]: print(ln)\n"
                      + "print('-----END RSA PRIVATE KEY-----', flush=True)\ntime.sleep(60)\n")
    body = _key_lines()
    env.spool_has(jid, body[0])
    rc, out1, _ = env.ctx("job", jid, "--wait", "--timeout", "1")
    assert rc == 124 and len(fake.requests) == 1, out1
    go.write_text("")
    env.spool_has(jid, "-----END RSA PRIVATE KEY-----")
    _forget_decider_interval(env, jid)
    rc, out2, _ = env.ctx("job", jid, "--wait", "--timeout", "1.5")
    assert rc == 124 and len(fake.requests) == 2, out2
    assert "redacted" in _sent_output(fake.requests[1])
    for text in (*(json.dumps(r["doc"]) for r in fake.requests), out1, out2):
        assert not [ln for ln in body if ln in text]


def test_a_long_token_straddling_the_input_cut_is_masked_whole(env, fake):
    """A 6 KB JWT that starts before the last max_input_bytes of the new
    output and ends inside them: its tail is not sent (the redaction reads
    as far back as `ctx decide` does)."""
    import random

    rng = random.Random(7)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    jwt = ("eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJ"
           + "".join(rng.choice(alphabet) for _ in range(6000)) + ".SIG" + "Q" * 40)
    env.decider(fake.url)
    jid = _start_file(env, "import time\n"
                      f"print('Authorization: Bearer ' + {jwt!r}, flush=True)\n"
                      "for i in range(110): print(f'build step {i:04d} ok ' + '.' * 22)\n"
                      "print('done printing', flush=True)\ntime.sleep(60)\n")
    env.spool_has(jid, "done printing")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "2")
    assert rc == 124 and len(fake.requests) == 1, out
    sent = fake.requests[0]["doc"]["input"]
    assert "build step 0109" in sent
    assert not [i for i in range(0, len(jwt) - 24, 12) if jwt[i:i + 24] in sent]


def test_redaction_reads_as_far_back_as_the_decider_and_ctx_decide():
    from ctx import decider, jobs
    from ctx.textutil import PEM_LOOKBEHIND_CHARS, REDACTION_CONTEXT_CHARS, TOKEN_RUN_SCAN_CHARS

    assert jobs._REDACTION_LOOKBEHIND == decider.CONTEXT_CHARS
    assert decider.CONTEXT_CHARS >= TOKEN_RUN_SCAN_CHARS + REDACTION_CONTEXT_CHARS
    assert decider.CONTEXT_CHARS >= PEM_LOOKBEHIND_CHARS + REDACTION_CONTEXT_CHARS


def test_a_decider_request_never_outlasts_the_bound(env, fake):
    """A-WAIT-1: a slow endpoint (it answers only when the test ends) gets
    at most the time left before the bound, so the wait returns at its bound
    and says so; the request is recorded as timed out."""
    env.decider(fake.url, extra="timeout_ms = 10000\n")
    fake.hold = threading.Event()
    jid = env.start(QUIET_LINES)
    env.spool_has(jid, "step-5")
    t0 = time.monotonic()
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "1")
    took = time.monotonic() - t0
    assert rc == 124, out
    assert " · waited 1s (--timeout) · " in _header(out)
    assert len(fake.requests) == 1
    assert took < 3.0, took  # 10 s before: the request ran its own timeout out
    assert _ledger(env)[-1]["error"] == "timeout"


def test_too_little_time_left_sends_no_request(env, fake):
    from ctx import jobs

    pol = type("P", (), {"timeout_ms": 2000})()
    assert jobs._decider_window(pol, None, 5.0) is pol
    assert jobs._decider_window(pol, 10.0, 7.0) is pol
    assert jobs._decider_window(pol, 10.0, 9.95) is None
    from ctx.config import DeciderPolicy

    real = DeciderPolicy(mode="on", timeout_ms=2000)
    assert jobs._decider_window(real, 10.0, 9.5).timeout_ms == 500
    assert jobs._decider_window(pol, 10.0, 9.5) is None  # cannot be shortened: not sent


# ------------------------------------------------------------ the job's environment
_ENV_PROBE = ('echo "PP=${PYTHONPATH-unset}"; echo "GC=${GIT_CEILING_DIRECTORIES-unset}"; '
              'echo "GD=${GIT_DISCOVERY_ACROSS_FILESYSTEM-unset}"; '
              'git rev-parse --show-toplevel 2>&1; echo "git=$?"')


@pytest.mark.parametrize("pythonpath", [None, "/opt/project/lib"])
def test_a_job_runs_in_the_environment_a_foreground_run_gives(env, monkeypatch, pythonpath):
    """`--bg-after T --passthrough` prints the bytes a foreground
    `--passthrough` prints for a command whose output depends on its
    environment: ctx's own PYTHONPATH (the supervisor's) does not reach the
    command, and run_capture's git ceiling does."""
    if pythonpath is None:
        monkeypatch.delenv("PYTHONPATH", raising=False)
    else:
        monkeypatch.setenv("PYTHONPATH", pythonpath)
    monkeypatch.delenv("GIT_CEILING_DIRECTORIES", raising=False)
    monkeypatch.delenv("GIT_DISCOVERY_ACROSS_FILESYSTEM", raising=False)
    parent = env.tmp / "gitparent"
    ws = parent / "ws"
    ws.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "."], cwd=parent, check=True)
    (ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    for root in (env.root, ws):  # a git workspace, and a plain one inside a repository
        env.root = root
        fg = env.ctx("run", "--passthrough", "--shell", "--", _ENV_PROBE)
        bg = env.ctx("run", "--bg-after", "30", "--passthrough", "--shell", "--", _ENV_PROBE)
        assert bg == fg, (root, fg, bg)
        assert f"PP={pythonpath or 'unset'}\n" in fg[1]
        assert "GD=0\n" in fg[1]
    # git stopped at the workspace instead of finding the repository around it
    assert "\ngit=128\n" in fg[1] and f"\n{parent}\n" not in fg[1]


def test_the_supervisor_hands_the_command_its_environment():
    from ctx import jobs

    environ = {"PYTHONPATH": "/ctx/src:/user", "KEEP": "1",
               jobs.CHILD_ENV_VAR: json.dumps({"PYTHONPATH": "/user", "GIT_X": "0",
                                               "DROP": None})}
    environ["DROP"] = "gone"
    child = jobs._child_env(environ)
    assert child == {"PYTHONPATH": "/user", "KEEP": "1", "GIT_X": "0"}
    assert jobs.CHILD_ENV_VAR not in environ  # nothing started later sees the hand-over
    assert jobs._child_env({"A": "1", jobs.CHILD_ENV_VAR: "{bad"}) == {"A": "1"}


# ------------------------------------------------------------ delivery and the relay
def _relay_rows(env) -> list[dict]:
    from ctx import relay

    return relay.pending(env.root, "claude")


def _supervisor_gone(env, jid: str) -> None:
    from ctx.jobs import _pid_alive

    pid = int((env.jobdir(jid) / "launcher.pid").read_text())
    _until(lambda: not _pid_alive(pid), 20, f"supervisor of {jid} never exited")


def test_a_job_printed_inline_is_finalized_under_the_printed_address(env):
    """`--bg-after T --passthrough` that ends inside the window records what
    it printed: `ctx jobs` lists the job finalized under the run address the
    transcript got, and `ctx job <id>` shows that, not a second digest."""
    rc, out, _ = env.ctx("run", "--bg-after", "30", "--passthrough", "--shell", "--", "echo hi")
    assert rc == 0 and out.startswith("hi\n"), out
    run = re.search(r"\[ctx run:([0-9a-f]+) · exit 0\]", out).group(1)
    listing = env.ctx("jobs")[1]
    m = re.search(r"job:([0-9a-f]{12})  finalized → run:([0-9a-f]+)  · echo hi", listing)
    assert m and m.group(2) == run, listing
    rc, again, _ = env.ctx("job", m.group(1))
    assert rc == 0
    assert again.startswith(f"[ctx job:{m.group(1)} finalized → run:{run}]\nhi\n"), again


def test_a_job_printed_inline_is_never_announced(env):
    """A job watch hears about a job `ctx run` handed back as a handle, not
    about one whose result `ctx run --bg-after T` already printed inline."""
    from ctx import relay

    relay.watch(env.root, subscriber="claude", topic="job", action="report")
    rc, out, _ = env.ctx("run", "--bg-after", "30", "--passthrough", "--shell", "--", "echo hi")
    assert rc == 0 and out.startswith("hi\n")
    jid = re.search(r"job:([0-9a-f]{12})", env.ctx("jobs")[1]).group(1)
    _supervisor_gone(env, jid)
    assert not (env.jobdir(jid) / "backgrounded").exists()
    assert _relay_rows(env) == []

    go = env.trigger()
    rc, out, _ = env.ctx("run", "--bg-after", "0.3", "--", sys.executable, "-c",
                         "import os, time\n" + _wait_for_trigger(go) + "print('late')\n")
    assert rc == 0 and "backgrounded" in out, out
    late = re.search(r"job:([0-9a-f]{12})", out).group(1)
    env.jobs.append(late)
    assert (env.jobdir(late) / "backgrounded").exists()
    go.write_text("")
    _until(lambda: len(_relay_rows(env)) == 1, 30, "the backgrounded job was never announced")
    assert late in json.dumps(_relay_rows(env))


def test_a_job_is_announced_once_however_many_announcers_start(env):
    from ctx import relay
    from ctx.jobs import announce_job

    relay.watch(env.root, subscriber="claude", topic="job")
    jid = env.start("print('x')\n")  # --bg: handed back at once, so announced
    _until(lambda: len(_relay_rows(env)) == 1, 30, "never announced")
    ws, store = env.ws(), env.store()
    try:
        assert announce_job(ws, store, jid) is None  # another announcer published it
    finally:
        store.close()
    assert len(_relay_rows(env)) == 1


# ------------------------------------------------------------ review round 2
SRC = Path(__file__).resolve().parent.parent / "src"


def test_a_prompt_no_wait_woke_on_wakes_the_next_wait(env):
    """A prompt is reported only by a wait that woke on it (or on anything
    but a ready or match line, with the prompt in its status): one too fresh
    to wake a wait before its
    bound, or one a --done-only wait never looks for, wakes the next plain
    wait."""
    jid = env.start("import sys, time\nprint('step 1')\n"
                    "sys.stdout.write('Continue? [y/N] '); sys.stdout.flush()\ntime.sleep(60)\n")
    env.spool_has(jid, "[y/N]")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "0.3")
    assert rc == 124, out  # quiet for under 2 s at its bound: not an input wake yet
    rc, out, _ = env.ctx("job", jid, "--done-only", "--timeout", "2.5")
    assert rc == 124, out
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "20")
    assert rc == 0 and " · woke: input · " in _header(out), out
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "3")
    assert rc == 124, out  # reported by that wake: never again


def test_a_match_wake_shows_its_line_and_reads_on(env):
    """A wake names and shows the line it woke on, and the last line that
    would have woken it, even where neither is in the tail it shows; it
    reads on past them, so the whole backlog costs one wait and the next
    wait waits for output that is new to it."""
    rows = [f"line {i:02d}" + (" TARGET" if i in (7, 30) else "") for i in range(1, 41)]
    jid = env.start("import sys, time\nfor i in range(3): print(f'warn {i}', file=sys.stderr)\n"
                    f"sys.stderr.flush()\nfor ln in {rows!r}: print(ln)\n"
                    "print('end', flush=True)\ntime.sleep(60)\n")
    env.spool_has(jid, "end")
    env.spool_has(jid, "warn 2", "stderr")
    rc, out, _ = env.ctx("job", jid, "--match", "TARGET", "--timeout", "20")
    assert rc == 0, out
    lines = out.splitlines()
    assert lines[1] == "match: /TARGET/ at stdout line 7 (2 lines matched, the last at stdout line 30)"
    assert "stdout 41 lines (+41) · stderr 3 lines (+3)" in lines[0]
    assert "behind:" not in out
    # The two matches, then the tail (9 stdout lines; stderr gets 3).
    assert lines[2:6] == ["  line 07 TARGET", "  …", "  line 30 TARGET", "  …"], out
    assert lines[6:15] == [f"  line {i:02d}" for i in range(33, 41)] + ["  end"], out
    assert lines[15:19] == ["stderr:", "  warn 0", "  warn 1", "  warn 2"], out
    rc, out, _ = env.ctx("job", jid, "--match", "TARGET", "--timeout", "1")
    assert rc == 124 and "stdout 41 lines (+0) · stderr 3 lines (+0)" in _header(out), out


def test_a_backlog_of_ready_lines_costs_one_wait(env):
    """A watcher's rebuilds: several ready lines, then an error. One wait
    wakes on the first, counts the rest and shows the error after them;
    the next wait has nothing new to wake on."""
    jid = env.start("import time\nprint('Listening on port 3000')\n"
                    "for i in range(1, 5): print(f'rebuild {i}: webpack compiled successfully')\n"
                    "print('rebuild 5: ERROR in ./src/app.ts: TS2304', flush=True)\n"
                    "time.sleep(60)\n")
    env.spool_has(jid, "rebuild 5")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "20")
    assert rc == 0, out
    lines = out.splitlines()
    assert " · woke: ready · " in lines[0] and "stdout 6 lines (+6)" in lines[0], out
    assert lines[1] == ("ready: stdout line 1 matched a server-ready pattern "
                        "(5 lines matched, the last at stdout line 5)")
    assert lines[2:9] == (["  Listening on port 3000"]
                          + [f"  rebuild {i}: webpack compiled successfully" for i in range(1, 5)]
                          + ["  rebuild 5: ERROR in ./src/app.ts: TS2304", "next:"]), out
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "1")
    assert rc == 124 and "stdout 6 lines (+0)" in _header(out), out


def test_a_backlog_of_matches_costs_one_wait(env):
    jid = env.start("import time\nfor i in range(1, 31): print(f'epoch {i}/100 done')\n"
                    "time.sleep(60)\n")
    env.spool_has(jid, "epoch 30/100")
    rc, out, _ = env.ctx("job", jid, "--match", r"epoch \d+/100 done", "--timeout", "20")
    assert rc == 0, out
    lines = out.splitlines()
    assert lines[1] == (r"match: /epoch \d+/100 done/ at stdout line 1 "
                        "(30 lines matched, the last at stdout line 30)")
    assert lines[2:16] == ["  epoch 1/100 done", "  …"] + [
        f"  epoch {i}/100 done" for i in range(19, 31)], out
    rc, out, _ = env.ctx("job", jid, "--match", r"epoch \d+/100 done", "--timeout", "1")
    assert rc == 124 and "(+0)" in _header(out), out


def test_a_match_names_the_wake_before_a_ready_line(env):
    """The line --match asked for is the one a wake names and shows, even
    after a ready line and far from the tail."""
    jid = env.start("import time\nprint('Listening on port 3000')\n"
                    "for i in range(20): print(f'req {i}')\nprint('ERROR boom')\n"
                    "for i in range(20): print(f'tick {i}')\nprint('end', flush=True)\n"
                    "time.sleep(60)\n")
    env.spool_has(jid, "end")
    rc, out, _ = env.ctx("job", jid, "--match", "ERROR", "--timeout", "20")
    assert rc == 0 and " · woke: match · " in _header(out), out
    lines = out.splitlines()
    assert lines[1:4] == ["match: /ERROR/ at stdout line 22", "  ERROR boom", "  …"], out


def test_a_bound_that_shows_a_prompt_says_it_is_one(env, monkeypatch):
    """A prompt that has not been quiet long enough to wake this wait is
    shown, and the status says what it is rather than that there is none."""
    from ctx import jobs

    monkeypatch.setattr(jobs, "_INPUT_QUIET_S", 3600.0)
    jid = env.start("import sys, time\nprint('starting')\n"
                    "sys.stdout.write('Overwrite existing file? [y/N] ')\nsys.stdout.flush()\n"
                    "time.sleep(60)\n")
    env.spool_has(jid, "[y/N]")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "0.5")
    assert rc == 124, out
    lines = out.splitlines()
    assert lines[1] == ("no completion or ready line in the new output; the last line looks "
                        "like a prompt, not quiet for 3600s yet (the next wait wakes on it "
                        "once it is)"), out
    assert "  Overwrite existing file? [y/N] " in lines
    rc, out, _ = env.ctx("job", jid, "--done-only", "--timeout", "0.5")
    assert rc == 124 and out.splitlines()[1] == "no completion in the new output", out


@pytest.mark.parametrize("flags", [("--wait",), ("--done-only", "--timeout", "1"),
                                   ("--match", "x", "--timeout", "1"), ()])
def test_a_wait_on_a_job_id_that_does_not_resolve_exits_2(env, flags):
    """CLI.md and WAITING.md: exit 2 before any waiting, as a plain look."""
    t0 = time.monotonic()
    rc, out, err = env.ctx("job", "deadbeef0000", *flags)
    assert rc == 2 and out == "" and "unknown job 'deadbeef0000'" in err, (rc, out, err)
    assert time.monotonic() - t0 < 5


def test_a_job_whose_launcher_died_in_the_window_is_announced(env):
    """`ctx run --bg-after T` stopped inside its window (its host's call
    timed out) printed neither the result nor a handle: the relay is then
    told when the job ends, as for a backgrounded one."""
    from ctx import relay

    relay.watch(env.root, subscriber="claude", topic="job", action="report")
    go = env.trigger()
    launcher = subprocess.Popen(
        [sys.executable, "-m", "ctx", "--workspace", str(env.root), "run", "--bg-after", "120",
         "--", sys.executable, "-c", "import os, time\n" + _wait_for_trigger(go) + "print('late')\n"],
        env={**os.environ, "PYTHONPATH": str(SRC)}, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    try:
        found: list[str] = []

        def started() -> bool:
            found[:] = re.findall(r"job:([0-9a-f]{12})", env.ctx("jobs")[1])
            return bool(found) and (env.jobdir(found[0]) / "launcher.pid").exists()

        _until(started, 30, "the job never started")
        env.jobs.append(found[0])
    finally:
        launcher.kill()
        launcher.wait(30)
    go.write_text("")
    _until(lambda: len(_relay_rows(env)) == 1, 30, "the job was never announced")
    assert found[0] in json.dumps(_relay_rows(env))
    assert not (env.jobdir(found[0]) / "backgrounded").exists()


def test_a_job_the_daemon_ran_for_a_client_that_died_in_the_window_is_announced(env):
    """`ctx-client run --bg-after T` stopped inside its window: the resident
    daemon ran the `ctx run`, but the launcher is the client, so the job is
    announced when it ends, and the daemon does not mark as delivered a
    result it can only print to a client that is gone."""
    if not hasattr(__import__("socket"), "SO_PEERCRED"):
        pytest.skip("the daemon reads its client's pid with SO_PEERCRED (Linux)")
    from ctx import daemon, relay

    relay.watch(env.root, subscriber="claude", topic="job", action="report")
    go = env.trigger()
    sock_dir = env.tmp / "sock"
    sock_dir.mkdir(mode=0o700)
    sock = sock_dir / "d.sock"
    sub_env = {**os.environ, "PYTHONPATH": str(SRC)}
    server = subprocess.Popen(
        [sys.executable, "-P", "-m", "ctx", "daemon", "serve", "--socket", str(sock),
         "--idle-seconds", "120"],
        env=sub_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    client = None
    try:
        def serving() -> bool:
            try:
                return bool(daemon.request({"op": "ping"}, socket_path=sock, timeout=1.0).get("ok"))
            except (OSError, daemon.DaemonError):
                return False

        _until(serving, 30, "the daemon never answered")
        argv = ["--workspace", str(env.root), "run", "--bg-after", "120", "--", sys.executable,
                "-c", "import os, time\n" + _wait_for_trigger(go) + "print('late')\n"]
        client = subprocess.Popen(
            [sys.executable, "-c",
             "import sys, json\nfrom pathlib import Path\nfrom ctx import daemon\n"
             "daemon.request(json.loads(sys.argv[1]), socket_path=Path(sys.argv[2]), "
             "timeout=300)\n",
             json.dumps({"op": "run", "cwd": str(env.root), "argv": argv}), str(sock)],
            env=sub_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        found: list[str] = []

        def started() -> bool:
            found[:] = re.findall(r"job:([0-9a-f]{12})", env.ctx("jobs")[1])
            return bool(found) and (env.jobdir(found[0]) / "launcher.pid").exists()

        _until(started, 30, "the job never started")
        env.jobs.append(found[0])
        meta = json.loads((env.jobdir(found[0]) / "meta.json").read_text(encoding="utf-8"))
        assert meta["launcherPid"] == client.pid != server.pid
        client.kill()
        client.wait(30)
        go.write_text("")
        _until(lambda: len(_relay_rows(env)) == 1, 30, "the job was never announced")
        assert found[0] in json.dumps(_relay_rows(env))
        jobdir = env.jobdir(found[0])
        assert not (jobdir / "delivered").exists() and not (jobdir / "backgrounded").exists()
    finally:
        go.write_text("")  # the daemon's run ends with the job
        if client is not None and client.poll() is None:
            client.kill()
            client.wait(30)
        try:
            daemon.stop_daemon(socket_path=sock)
        except (OSError, daemon.DaemonError):
            pass
        try:
            server.wait(30)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(30)


def test_a_printed_result_and_another_finalizer_never_mix_their_records(env, monkeypatch):
    """record_delivered and finalize_job hold the job's lock: a finalizer
    that starts while the launcher records what it printed waits, then
    keeps that record, so the digest and finalized.json name one run."""
    from ctx import jobs
    from ctx.store import Store

    jid = env.start("print('x')\n")
    jobdir = env.jobdir(jid)
    _until(lambda: '"done"' in (jobdir / "meta.json").read_text(), 30, "the job never ended")
    ws, store = env.ws(), env.store()
    try:
        manifest = jobs.job_capture_manifest(ws, store, jid)
    finally:
        store.close()
    assert manifest is not None
    real_write = jobs._atomic_write
    wrote_digest, resume = threading.Event(), threading.Event()

    def write(path, data):
        real_write(path, data)
        if Path(path).name == "digest" and threading.current_thread().name == "printer":
            wrote_digest.set()
            resume.wait(10)

    monkeypatch.setattr(jobs, "_atomic_write", write)

    def finalize() -> None:
        st = Store(ws.workspace_id)
        try:
            jobs.finalize_job(ws, st, jid)
        finally:
            st.close()

    def record() -> None:
        st = Store(ws.workspace_id)
        try:
            jobs.record_delivered(st, jid, "PRINTED INLINE\n", manifest)
        finally:
            st.close()

    printer = threading.Thread(target=record, name="printer")
    printer.start()
    assert wrote_digest.wait(20)
    other = threading.Thread(target=finalize, name="other")
    other.start()
    other.join(1.0)  # the other finalizer's chance to write between the two files
    resume.set()
    printer.join(20)
    other.join(30)
    assert not printer.is_alive() and not other.is_alive()
    assert (jobdir / "digest").read_text(encoding="utf-8") == "PRINTED INLINE\n"
    rec = json.loads((jobdir / "finalized.json").read_text(encoding="utf-8"))
    assert rec["manifestId"] == str(manifest["id"]).removeprefix("sha256:")


def test_a_wait_on_a_job_that_never_started_is_what_ctx_job_prints(env):
    rc, out, _ = env.ctx("run", "--bg", "--", "ctx-no-such-program-4b7e")
    assert rc == 0, out
    jid = re.search(r"job:([0-9a-f]{12})", out).group(1)
    env.jobs.append(jid)
    _until(lambda: '"failed"' in (env.jobdir(jid) / "meta.json").read_text(), 30,
           "the launch never failed")
    plain = env.ctx("job", jid)
    assert plain[0] == 3 and "command not found" in plain[1]
    for flags in (["--wait"], ["--done-only"], ["--match", "x"], ["--stall", "5"]):
        assert env.ctx("job", jid, *flags, "--timeout", "5") == plain, flags


def test_an_unbounded_timeout_with_the_decider_asks_and_wakes(env, fake):
    """`--timeout inf` is no bound: the decider's window is its own timeout
    (in shadow or on), never an overflow."""
    import math

    from ctx import jobs
    from ctx.config import DeciderPolicy

    for mode in ("shadow", "on"):
        pol = DeciderPolicy(mode=mode, timeout_ms=2000)
        assert jobs._decider_window(pol, math.inf, 5.0) is pol
    env.decider(fake.url)
    fake.p["attention"] = 0.95
    jid = env.start("import time\nprint('FATAL: disk full')\ntime.sleep(30)\n")
    env.spool_has(jid, "FATAL")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "inf")
    assert rc == 0 and " · woke: attention · " in _header(out), out


def test_bg_after_without_passthrough_prints_what_a_foreground_run_prints(env):
    """The reflex arc and the delivery plan apply to a `ctx run --bg-after
    T` (no --passthrough) that ends in its window, as to the same run in
    the foreground: the second identical failing run is densified."""
    script = "for i in range(3000): print('line', i)\nraise SystemExit(1)"
    outs: dict[str, list] = {}
    first = env.root
    for label in ("fg", "bg"):
        env.root = env.tmp / label
        env.root.mkdir()
        (env.root / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "."], cwd=env.root, check=True)
        flags = ["--bg-after", "30"] if label == "bg" else []
        outs[label] = [env.ctx("run", *flags, "--", sys.executable, "-c", script)
                       for _ in range(2)]
    env.root = first

    def norm(res):
        return (res[0], re.sub(r"\b(run|job):[0-9a-f]+", r"\1:ID", res[1]), res[2])

    assert [norm(r) for r in outs["bg"]] == [norm(r) for r in outs["fg"]]
    assert outs["bg"][1][1].startswith("densified: re-run detected")


def test_the_decider_is_sent_a_partial_line_only_when_it_is_a_prompt(env, fake):
    """An unterminated last line that is not a prompt can be half a secret
    the redaction cannot see yet: it is sent once its line ends."""
    env.decider(fake.url)
    go = env.trigger()
    half, rest = "db_password = " + SECRET[:14], SECRET[14:]
    jid = _start_file(env, "import os, sys, time\nprint('connecting', flush=True)\n"
                      f"sys.stdout.write({half!r}); sys.stdout.flush()\n"
                      + _wait_for_trigger(go)
                      + f"print({rest!r}, flush=True)\nprint('retrying', flush=True)\n"
                      "time.sleep(60)\n")
    env.spool_has(jid, half)
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "1.5")
    assert rc == 124 and len(fake.requests) == 1, out
    sent = _sent_output(fake.requests[0])
    assert "connecting" in sent and SECRET[:10] not in sent
    go.write_text("")
    env.spool_has(jid, "retrying")
    _forget_decider_interval(env, jid)
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "1.5")
    assert rc == 124 and len(fake.requests) == 2, out
    sent = _sent_output(fake.requests[1])
    assert "retrying" in sent and SECRET[:10] not in sent and rest not in sent


def test_an_interrupted_wait_still_keeps_the_decider_interval(env, fake, monkeypatch):
    """The time of a request is recorded before it is sent, so a wait
    stopped after asking (or one running beside it) does not ask again
    inside min_interval_s."""
    from ctx import jobs

    env.decider(fake.url)  # min_interval_s = 5
    jid = env.start("import time\nfor i in range(400):\n    print(f'line {i}'); time.sleep(0.1)\n")
    env.spool_has(jid, "line 1")
    real = jobs._ask_decider

    def ask_then_stop(*a, **kw):
        real(*a, **kw)
        raise KeyboardInterrupt

    monkeypatch.setattr(jobs, "_ask_decider", ask_then_stop)
    with pytest.raises(KeyboardInterrupt):
        from ctx.cli import main

        main(["--workspace", str(env.root), "job", jid, "--wait", "--timeout", "20"])
    assert len(fake.requests) == 1
    monkeypatch.setattr(jobs, "_ask_decider", real)
    rc, _, _ = env.ctx("job", jid, "--wait", "--timeout", "1.5")
    assert rc == 124
    assert len(fake.requests) == 1
    assert len(_ledger(env)) == 1  # not asked again, not even answered from the memo


def test_until_says_when_a_failed_decider_left_it_unjudged(env, fake):
    env.decider(fake.url)
    fake.status = 500
    jid = env.start(QUIET_LINES)
    env.spool_has(jid, "step-5")
    rc, out, _ = env.ctx("job", jid, "--until", "the build finished", "--timeout", "1.5")
    assert rc == 124, out
    lines = out.splitlines()
    assert lines[2] == ("until: not judged: the decider failed (http 500); "
                        "--match REGEX wakes on a line without it")


def test_announce_after_the_relay_was_told_says_so(env):
    from ctx import relay

    relay.watch(env.root, subscriber="claude", topic="job")
    jid = env.start("print('x')\n")
    _until(lambda: len(_relay_rows(env)) == 1, 30, "never announced")
    rc, out, _ = env.ctx("job", jid, "--announce")
    assert rc == 0 and out == f"job {jid} finalized · already announced, nothing queued\n"
    assert len(_relay_rows(env)) == 1



def test_a_wake_shows_its_line_before_a_line_of_carriage_return_updates(env):
    """A progress bar's updates, split by carriage returns, are one spool
    line however many lines of the status they fill: the line a wake woke on
    before them is still shown, with `…` for the updates left out, and the
    next wait has nothing new to wake on."""
    jid = env.start("import sys, time\nprint('epoch 3/100 done, val_loss=0.42')\n"
                    "for p in range(0, 101, 5): sys.stdout.write(f'\\repoch 4: {p:3d}%')\n"
                    "sys.stdout.write('\\n'); sys.stdout.flush()\ntime.sleep(60)\n")
    env.spool_has(jid, "epoch 4: 100%\n")
    rc, out, _ = env.ctx("job", jid, "--match", r"epoch \d+/100 done", "--timeout", "20")
    assert rc == 0 and "stdout 2 lines (+2)" in _header(out), out
    lines = out.split("\n")
    assert lines[1] == r"match: /epoch \d+/100 done/ at stdout line 1", out
    assert lines[2:17] == (["  epoch 3/100 done, val_loss=0.42", "  …"]
                           + [f"  epoch 4: {p:3d}%" for p in range(45, 101, 5)] + ["next:"]), out
    rc, out, _ = env.ctx("job", jid, "--match", r"epoch \d+/100 done", "--timeout", "1")
    assert rc == 124 and "(+0)" in _header(out), out


def test_a_wake_shows_its_line_when_the_tail_leaves_its_stream_none(env):
    """With `--tail 1` and new stderr, stderr takes the one line; the stdout
    line the wake woke on is still shown. `--tail 0` still shows none."""
    jid = env.start("import sys, time\nprint('warn: deprecated', file=sys.stderr)\n"
                    "sys.stderr.flush()\nprint('ERROR: step 3 failed')\n"
                    "for i in range(5): print(f'cleanup {i}')\nsys.stdout.flush()\n"
                    "time.sleep(60)\n")
    env.spool_has(jid, "cleanup 4")
    env.spool_has(jid, "warn: deprecated", "stderr")
    rc, out, _ = env.ctx("job", jid, "--match", "ERROR", "--tail", "1", "--timeout", "20")
    assert rc == 0, out
    lines = out.splitlines()
    assert lines[1:6] == ["match: /ERROR/ at stdout line 1", "  ERROR: step 3 failed", "  …",
                          "stderr:", "  warn: deprecated"], out
    jid = env.start("print('ERROR: step 3 failed', flush=True)\nimport time\ntime.sleep(60)\n")
    env.spool_has(jid, "ERROR")
    rc, out, _ = env.ctx("job", jid, "--match", "ERROR", "--tail", "0", "--timeout", "20")
    assert rc == 0 and out.splitlines()[1:3] == ["match: /ERROR/ at stdout line 1", "next:"], out


@pytest.mark.parametrize("flags", [("--wait",), ("--done-only", "--match", "Listening")])
def test_a_prompt_after_the_line_a_wake_named_wakes_the_next_wait(env, flags):
    """A ready or match wake names a complete line. A prompt after it, in the
    same status, has not been reported: the next plain wait wakes `input` on
    it, and the wait after that does not."""
    jid = env.start("import sys, time\nprint('Listening on port 3000')\n"
                    "sys.stdout.write('Overwrite existing file? [y/N] ')\nsys.stdout.flush()\n"
                    "time.sleep(60)\n")
    env.spool_has(jid, "[y/N]")
    rc, out, _ = env.ctx("job", jid, *flags, "--timeout", "20")
    assert rc == 0 and " · woke: input · " not in _header(out), out
    assert "  Overwrite existing file? [y/N] " in out.splitlines(), out
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "8")
    assert rc == 0 and " · woke: input · " in _header(out), out
    assert out.splitlines()[1] == "input: the last line looks like a prompt", out
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "1")
    assert rc == 124, out


def test_a_wake_shows_the_update_it_woke_on_in_a_line_of_carriage_returns(env):
    """`tqdm.write` and tqdm's logging redirect clear the bar with a carriage
    return and print the message at the end of the bar's spool line, and a
    match can come in any update of such a line: the status shows the
    update the wake woke on, not the start of the line, and never a raw
    carriage return."""
    jid = env.start(
        "import sys, time\n"
        "for i in range(21): sys.stdout.write(f'\\r{i * 2:3d}%|bar| {i}/50')\n"
        "sys.stdout.write('\\r' + ' ' * 40 + '\\r')\n"
        "sys.stdout.write('ERROR: sample 20 has NaN loss\\n')\n"
        "for i in range(20, 51): sys.stdout.write(f'\\r{i * 2:3d}%|bar| {i}/50')\n"
        "sys.stdout.write('\\n'); sys.stdout.flush()\ntime.sleep(60)\n")
    env.spool_has(jid, "50/50\n")
    rc, out, _ = env.ctx("job", jid, "--match", "ERROR", "--timeout", "20")
    assert rc == 0 and "stdout 2 lines (+2)" in _header(out), out
    lines = out.split("\n")
    assert lines[1:4] == ["match: /ERROR/ at stdout line 1", "  ERROR: sample 20 has NaN loss",
                          "  …"], out
    assert lines[4:17] == [f"  {i * 2:3d}%|bar| {i}/50" for i in range(39, 51)] + ["next:"], out
    assert "\r" not in out
    rc, out, _ = env.ctx("job", jid, "--match", "ERROR", "--timeout", "1")
    assert rc == 124 and "(+0)" in _header(out), out

    jid = env.start(
        "import sys, time\n"
        "for i in range(60): sys.stdout.write(f'\\rstep {i}' + (' ERROR: disk full' if i == 30 else ''))\n"
        "sys.stdout.write('\\n'); sys.stdout.flush()\ntime.sleep(60)\n")
    env.spool_has(jid, "step 59\n")
    rc, out, _ = env.ctx("job", jid, "--match", "ERROR", "--timeout", "20")
    assert rc == 0, out
    lines = out.split("\n")
    assert lines[1:3] == ["match: /ERROR/ at stdout line 1", "  step 30 ERROR: disk full"], out
    assert "\r" not in out


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_message_after_a_long_running_bar_still_wakes(env, stream):
    """The rules read a line's first 8192 characters; a bar that refreshed
    for a while (here 400 updates, about 12 KiB) puts a `tqdm.write` message
    past that, at the end of its spool line. The line's last update is read
    too, so the message still wakes the wait and is what the status shows;
    an update in the middle of the line past the limit is not read."""
    jid = env.start(
        "import sys, time\n"
        f"s = sys.{stream}\n"
        "for i in range(400): s.write(f'\\r{i // 4:3d}%|bar| {i}/400 [00:{i:02d}<00:10, 9.9it/s]')\n"
        "s.write('\\r' + ' ' * 40 + '\\r')\n"
        "s.write('ERROR: step 190 loss is NaN\\n')\n"
        "s.write('\\rlater bar\\n'); s.flush()\ntime.sleep(60)\n")
    env.spool_has(jid, "later bar\n", stream)
    rc, out, _ = env.ctx("job", jid, "--match", "ERROR", "--timeout", "20")
    assert rc == 0, out
    lines = out.split("\n")
    shown = lines[2:4] if stream == "stderr" else lines[2:3]
    assert lines[1] == f"match: /ERROR/ at {stream} line 1", out
    assert shown[-1] == "  ERROR: step 190 loss is NaN", out
    assert "\r" not in out
    rc, out, _ = env.ctx("job", jid, "--match", "ERROR", "--timeout", "1")
    assert rc == 124 and "(+0)" in _header(out), out


def test_only_a_long_lines_last_update_is_read_past_the_limit():
    from ctx.jobs import _MATCH_LINE_CHARS, _line_rule

    bar = "".join(f"\r{i:4d}/999 compiling" for i in range(_MATCH_LINE_CHARS // 10))
    assert _line_rule(bar + "\rERROR: x", match=re.compile("ERROR"), done_only=False) == "match"
    assert _line_rule(bar + "\rServer listening on :8000", match=None, done_only=False) == "ready"
    assert _line_rule(bar + "\rServer listening on :8000", match=None, done_only=True) is None
    # Past the limit, only the last update: one in the middle is not read.
    assert _line_rule(bar + "\rERROR: x" + bar, match=re.compile("ERROR"), done_only=False) is None
    # A long line without carriage returns is read as before.
    assert _line_rule("x" * _MATCH_LINE_CHARS + "ERROR", match=re.compile("ERROR"),
                      done_only=False) is None
    # An update that starts before the limit and ends past it is read whole.
    for h in range(_MATCH_LINE_CHARS - 30, _MATCH_LINE_CHARS):
        line = "x" * h + "\rERROR: step 190 loss is NaN"
        assert _line_rule(line, match=re.compile("loss is NaN"), done_only=False) == "match", h
        line = "x" * h + "\rServer listening on http://localhost:8000"
        assert _line_rule(line, match=None, done_only=False) == "ready", h
    # A slice of a line longer than one read may end inside its last piece
    # ("...on :8000 fa|iled to bind"): that piece is not read as an update.
    cut = bar + "\rServer listening on :8000 fa"
    assert _line_rule(cut, match=None, done_only=False, whole=False) is None
    assert _line_rule(bar + "\rERROR: tok", match=re.compile("ERROR"), done_only=False,
                      whole=False) is None


def test_a_secret_cut_by_a_read_never_wakes_a_wait_half_shown(env):
    """A line longer than one read (256 KiB) is scanned in slices. A message
    whose token the slice boundary cuts is not taken as the line's last
    update, so its first half is never shown, unmasked, in a status."""
    jid = env.start(
        "import sys, time\n"
        "bar = ''.join(f'\\r{i:7d}/9999999 [00:{i % 60:02d}<00:10, 9.9it/s]' for i in range(20000))\n"
        f"sys.stdout.write(bar[:262144 - 30] + '\\rERROR: token={SECRET} rejected\\n')\n"
        "sys.stdout.flush()\ntime.sleep(60)\n")
    env.spool_has(jid, " rejected\n")
    outs = [env.ctx("job", jid, "--match", "ERROR", "--timeout", t)[1] for t in ("3", "1")]
    for out in outs:
        assert SECRET[:12] not in out, out


@pytest.mark.parametrize("tail", [(), ("--tail", "1")])
def test_a_wake_shows_its_stderr_line_when_the_stderr_tail_is_empty(env, tail):
    """A stderr line a wake woke on is shown even when the stderr tail has no
    line (the last new line is longer than the window the tail reads), as
    the stdout line is."""
    jid = env.start("import sys, time\nprint('ERROR: boom', file=sys.stderr)\n"
                    "print('x' * 70000, file=sys.stderr)\nsys.stderr.flush()\n"
                    "time.sleep(60)\n")
    env.spool_has(jid, "x" * 70000 + "\n", "stderr")
    rc, out, _ = env.ctx("job", jid, "--match", "ERROR", *tail, "--timeout", "20")
    assert rc == 0 and "stderr 2 lines (+2)" in _header(out), out
    assert out.splitlines()[1:6] == ["match: /ERROR/ at stderr line 1", "stderr:",
                                     "  ERROR: boom", "  …", "next:"], out
    rc, out, _ = env.ctx("job", jid, "--match", "ERROR", "--timeout", "1")
    assert rc == 124 and "stderr 2 lines (+0)" in _header(out), out


@pytest.mark.parametrize("n_lines, n", [(2, 3), (11, 12), (10, 12), (7, 12), (12, 12), (3, 2)])
def test_a_tail_of_fewer_lines_than_asked_is_all_of_them(n_lines, n):
    from ctx.jobs import _tail_of

    lines = list(range(n_lines))
    assert _tail_of(lines, n) == lines[max(0, n_lines - n):]
    assert len(_tail_of(lines, n)) == min(n_lines, n)


def test_a_status_shows_every_new_line_its_budget_allows(env):
    """A wake shows up to 12 new lines and a bound up to 3; with fewer new
    lines than that, every one of them is shown (none is skipped by the next
    wait either, since it reports only what is new to it)."""
    jid = env.start("import time\nprint('FAILED tests/test_api.py::test_login - AssertionError')\n"
                    "for i in range(1, 11): print(f'  trace line {i}')\n"
                    "import sys; sys.stdout.flush()\ntime.sleep(60)\n")
    env.spool_has(jid, "trace line 10\n")
    rc, out, _ = env.ctx("job", jid, "--match", "FAILED", "--timeout", "20")
    assert rc == 0 and "stdout 11 lines (+11)" in _header(out), out
    assert out.splitlines()[1:14] == (
        ["match: /FAILED/ at stdout line 1",
         "  FAILED tests/test_api.py::test_login - AssertionError"]
        + [f"    trace line {i}" for i in range(1, 11)] + ["next:"]), out

    go = env.trigger()
    jid = env.start("import os, time\nprint('first', flush=True)\n" + _wait_for_trigger(go)
                    + "print('progress 1'); print('progress 2', flush=True)\ntime.sleep(60)\n")
    env.spool_has(jid, "first\n")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "0")
    assert rc == 124 and "stdout 1 lines (+1)" in _header(out), out
    go.touch()
    env.spool_has(jid, "progress 2\n")
    rc, out, _ = env.ctx("job", jid, "--wait", "--timeout", "1")
    assert rc == 124 and "stdout 3 lines (+2)" in _header(out), out
    assert out.splitlines()[2:5] == ["  progress 1", "  progress 2", "next:"], out
