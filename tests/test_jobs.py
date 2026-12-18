"""Acceptance: long-runner backgrounding (`ctx run --bg`, `ctx job`, `ctx jobs`).

The contract under test: a process that outruns its patience window is
backgrounded under a detached supervisor; its output is only ever a file you
address into. Finalization produces a REAL run manifest — retrieval works on
it identically to a foreground capture — and the digest is byte-identical to
a plain `ctx run` of the same command. Job ids are operational identity only
and never appear in the manifest or the digest body.
"""

import json
import os
import sys
import re
import subprocess
import time

import pytest

pytestmark = pytest.mark.sj_canary


@pytest.fixture()
def ws_store(tmp_path, monkeypatch):
    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    d = tmp_path / "proj"
    d.mkdir()
    (d / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "."], cwd=d, check=True)
    ws = resolve_workspace(str(d))
    return ws, Store(ws.workspace_id)


def _job_id(out: str) -> str:
    m = re.search(r"job:([0-9a-f]{12})", out)
    assert m, f"no job handle in output:\n{out}"
    return m.group(1)


def _run_short(out: str) -> str:
    m = re.search(r"run:([0-9a-f]{12})", out)
    assert m, f"no run handle in output:\n{out}"
    return m.group(1)


# ------------------------------------------------------------ fast + cheap
def test_bg_after_fast_command_matches_foreground_digest_bytes(ws_store, capsys):
    """(a) A command that finishes inside the patience window finalizes
    inline and emits the exact bytes a plain foreground run emits."""
    from ctx.cli import main

    ws, _ = ws_store
    root = str(ws.root)
    cmd = ["echo", "bg-parity-marker"]
    assert main(["--workspace", root, "run", "--"] + cmd) == 0
    fg = capsys.readouterr().out
    assert "run:" in fg and "bg-parity-marker" in fg
    assert main(["--workspace", root, "run", "--bg-after", "15", "--"] + cmd) == 0
    bg = capsys.readouterr().out
    assert bg == fg  # byte-for-byte, including the run:<id> (same manifest id)


def test_bg_failed_launch_reports_error(ws_store, capsys):
    """A missing program inside the --bg-after window reads as it does in the
    foreground: the same message and 127, the documented "command not found"
    (the hook now adds --bg-after to model-typed `ctx run -- <long-runner>`,
    which must not turn a missing pytest into a ctx internal error)."""
    from ctx.cli import main

    ws, _ = ws_store
    for extra in ([], ["--passthrough"]):
        fg_rc = main(["--workspace", str(ws.root), "run", *extra, "--", "ctx-no-such-cmd-xyz"])
        fg = capsys.readouterr()
        rc = main(["--workspace", str(ws.root), "run", "--bg-after", "10", *extra, "--",
                   "ctx-no-such-cmd-xyz"])
        bg = capsys.readouterr()
        assert rc == fg_rc == 127
        assert bg.err == fg.err == "ctx run: command not found: ctx-no-such-cmd-xyz\n"
        assert bg.out == fg.out == ""


# ------------------------------------------------------------- slow runner
def test_bg_slow_command_backgrounds_then_wait_finalizes(ws_store, capsys):
    """(b) Immediate handle, live partial spool, --wait finalize, retrieval."""
    from ctx.cli import main

    ws, store = ws_store
    root = str(ws.root)
    # Quoting splits the markers so they appear in *output* but never in the
    # command text the status echoes back.
    script = 'echo sta"rted"; sleep 1.5; echo fin"ished"'
    t0 = time.monotonic()
    assert main(["--workspace", root, "run", "--bg", "--shell", "--", script]) == 0
    assert time.monotonic() - t0 < 2.0  # handle returned immediately
    out = capsys.readouterr().out
    jid = _job_id(out)
    assert "backgrounded" in out and "--wait" in out

    time.sleep(0.6)  # let the first echo land in the spool
    assert main(["--workspace", root, "job", jid]) == 0
    status = capsys.readouterr().out
    assert "running" in status
    assert "started" in status  # partial spool is visible...
    assert "finished" not in status  # ...but only what actually ran

    assert main(["--workspace", root, "job", jid, "--wait", "--timeout", "20"]) == 0
    fin = capsys.readouterr().out
    assert f"[ctx job:{jid} finalized → run:" in fin
    assert "finished" in fin
    short = _run_short(fin.split("finalized → ")[1])

    # A later `ctx job <id>` replays the stored digest identically.
    assert main(["--workspace", root, "job", jid]) == 0
    assert capsys.readouterr().out == fin

    # (4) The manifest is a real capture: get/search work like foreground.
    assert main(["--workspace", root, "get", f"run:{short}#stdout", "--lines", "1:2"]) == 0
    got = capsys.readouterr().out
    assert "started" in got and "finished" in got
    assert main(["--workspace", root, "search", f"run:{short}", "finished"]) == 0
    assert "L2: finished" in capsys.readouterr().out


def test_kill_finalizes_partial_output_as_timeout(ws_store, capsys):
    """(c) --kill SIGKILLs the group; what spooled stays addressable under a
    timedOut-style result."""
    from ctx.cli import main

    ws, store = ws_store
    root = str(ws.root)
    assert main(
        ["--workspace", root, "run", "--bg", "--shell", "--", 'echo par"tial"-evidence; sleep 60']
    ) == 0
    jid = _job_id(capsys.readouterr().out)
    time.sleep(0.6)
    assert main(["--workspace", root, "job", jid, "--kill"]) == 0
    out = capsys.readouterr().out
    assert "killed · finalized → run:" in out
    short = _run_short(out.split("finalized → ")[1])

    manifest = store.get_manifest(short)
    assert manifest["result"]["timedOut"] is True
    assert manifest["result"]["exitCode"] is None
    assert manifest["result"]["signal"] == "SIGKILL"
    assert main(["--workspace", root, "get", f"run:{short}#stdout", "--lines", "1:1"]) == 0
    assert "partial-evidence" in capsys.readouterr().out


def test_jobs_lists_workspace_jobs(ws_store, capsys):
    """(d) `ctx jobs` lists ids, coarse state, and the finalized run handle."""
    from ctx.cli import main

    ws, _ = ws_store
    root = str(ws.root)
    assert main(["--workspace", root, "run", "--bg-after", "15", "--", "echo", "listed"]) == 0
    capsys.readouterr()
    assert main(["--workspace", root, "run", "--bg", "--shell", "--", "sleep 15"]) == 0
    running_jid = _job_id(capsys.readouterr().out)
    from ctx.jobs import job_state

    _, store = ws_store[0], ws_store[1]
    deadline = time.monotonic() + 10
    while job_state(store, running_jid) == "launching" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert main(["--workspace", root, "jobs"]) == 0
    listing = capsys.readouterr().out
    assert "[ctx jobs · 2]" in listing
    assert "finalized → run:" in listing
    assert f"job:{running_jid}" in listing and "running" in listing
    # cleanup: don't leak the sleeper past the test
    assert main(["--workspace", root, "job", running_jid, "--kill"]) == 0
    capsys.readouterr()


def test_job_id_never_enters_manifest_or_digest(ws_store, capsys):
    """(e) Operational identity stays operational: the job id appears in
    neither the finalized manifest bytes nor the stored digest body."""
    from ctx.cli import main
    from ctx.store import canonical_json

    ws, store = ws_store
    root = str(ws.root)
    assert main(
        ["--workspace", root, "run", "--bg", "--shell", "--", 'echo id"-hygiene"']
    ) == 0
    jid = _job_id(capsys.readouterr().out)
    assert main(["--workspace", root, "job", jid, "--wait", "--timeout", "20"]) == 0
    short = _run_short(capsys.readouterr().out)

    manifest = store.get_manifest(short)
    assert jid not in canonical_json(manifest).decode("utf-8")
    jobdir = store.audit_dir / "jobs" / jid
    digest = (jobdir / "digest").read_text(encoding="utf-8")
    assert jid not in digest
    # No pids or timestamps either: the manifest carries only declared keys.
    assert set(manifest) == {
        "schema", "workspaceId", "cwd", "argv", "shell",
        "result", "streams", "source", "digest", "id",
    }


def test_finalization_is_deterministic_across_repeats(ws_store):
    """Identical bytes + argv ⇒ identical manifest id, foreground or bg."""
    from ctx.jobs import finalize_job, start_job, wait_for_done

    ws, store = ws_store
    ids = set()
    for _ in range(2):
        jid = start_job(ws, store, ["echo", "det-check"])
        assert wait_for_done(store, jid, timeout=15)
        digest, manifest = finalize_job(ws, store, jid)
        ids.add(manifest["id"])
        assert digest.startswith("[ctx run:")
    assert len(ids) == 1


def test_status_spool_view_is_bounded(ws_store, capsys):
    """A flooding job's live status stays bounded: ≤ ~40 spool lines shown,
    long lines clipped, omission declared."""
    from ctx.cli import main

    ws, _ = ws_store
    root = str(ws.root)
    flood = "for i in $(seq 1 5000); do echo line-$i-" + "x" * 400 + "; done; sleep 15"
    assert main(["--workspace", root, "run", "--bg", "--shell", "--", flood]) == 0
    jid = _job_id(capsys.readouterr().out)
    time.sleep(0.8)
    assert main(["--workspace", root, "job", jid]) == 0
    status = capsys.readouterr().out
    lines = status.splitlines()
    assert len(lines) < 55  # ~40 spool lines + framing
    assert all(len(ln) < 260 for ln in lines)  # clipped
    assert "omitted" in status  # declared omission, never silent
    assert main(["--workspace", root, "job", jid, "--kill"]) == 0
    capsys.readouterr()


def test_bg_always_hands_back_an_address_even_when_the_child_is_instant(
    ws_store, capsys
):
    """`--bg` says "background immediately … transcript gets a job handle",
    so the handle cannot depend on losing a race with the supervisor.

    Expressed as a zero patience window it did: `wait_for_done` checks job
    state before it checks the deadline, so a child that finished first
    finalized inline and the transcript got no address. `echo` is instant, so
    this reproduces on any loaded machine — it went red in CI, not locally.
    Repeated because the failure is a race, and one green pass proves nothing.
    """
    from ctx.cli import main

    ws, _store = ws_store
    root = str(ws.root)
    for i in range(8):
        assert main(["--workspace", root, "run", "--bg", "--", "true"]) == 0
        out = capsys.readouterr().out
        assert "backgrounded" in out, f"attempt {i} finalized inline:\n{out}"
        _job_id(out)  # raises if no handle was printed


def test_bg_after_still_finalizes_inline_when_the_child_beats_the_window(
    ws_store, capsys
):
    """The patience window is `--bg-after`'s whole point, and it keeps it:
    a fast child inside the window prints the ordinary digest, not a handle."""
    from ctx.cli import main

    ws, _store = ws_store
    root = str(ws.root)
    assert main(
        ["--workspace", root, "run", "--bg-after", "20", "--shell", "--", "echo quick"]
    ) == 0
    out = capsys.readouterr().out
    assert "quick" in out and "backgrounded" not in out


# ------------------------------------------------- lost jobs (C24 from fx)
def _dead_pid() -> int:
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid  # reaped: nothing owns it, so os.kill(pid, 0) fails


def _orphaned_job(ws_store, *, spool=b"partial-evidence\n"):
    """A finished job whose meta is rewritten to what a crash leaves behind:
    a non-terminal state and pids that are both dead."""
    from ctx.jobs import _job_dir, _read_meta, _write_meta, start_job, wait_for_done

    ws, store = ws_store
    jid = start_job(ws, store, ["echo", "lost-seed"])
    assert wait_for_done(store, jid, timeout=15)
    jobdir = _job_dir(store, jid)
    meta = _read_meta(jobdir)
    for k in ("exitCode", "signal", "timedOut", "endedAt"):
        meta.pop(k, None)
    meta.update(state="running", pid=_dead_pid(), supervisorPid=_dead_pid())
    _write_meta(jobdir, meta)
    (jobdir / "stdout").write_bytes(spool)
    return jid, jobdir


def test_orphaned_running_job_is_lost_not_timed_out(ws_store):
    from ctx.jobs import LOST_NOTICE, _read_meta, job_status

    _, store = ws_store
    jid, jobdir = _orphaned_job(ws_store)
    first = job_status(store, jid)
    second = job_status(store, jid)
    assert first == second  # pure function of meta + spool: no clock drift
    assert f"job:{jid} lost" in first.splitlines()[0]
    assert first.splitlines()[2] == LOST_NOTICE  # right after the command line
    meta = _read_meta(jobdir)
    assert meta["state"] == "lost"
    assert meta["exitCode"] is None and meta["signal"] is None
    assert "timedOut" not in meta
    assert meta["orphaned"] is True and meta["orphaned_reason"] == "supervisor_gone"
    assert "partial-evidence" in first  # spool view unchanged


def test_lost_job_finalizes_with_notice_once_and_replays_identically(ws_store):
    from ctx.jobs import LOST_NOTICE, finalize_job, wait_for_done

    ws, store = ws_store
    jid, _ = _orphaned_job(ws_store)
    assert wait_for_done(store, jid, timeout=5) is True
    digest, manifest = finalize_job(ws, store, jid)
    assert digest.count(LOST_NOTICE) == 1
    assert manifest["result"]["exitCode"] is None
    assert manifest["result"]["signal"] is None
    assert manifest["result"]["timedOut"] is False
    assert LOST_NOTICE not in json.dumps(manifest)  # identity stays bytes + argv
    again, again_manifest = finalize_job(ws, store, jid)
    assert again == digest and again_manifest["id"] == manifest["id"]


def test_lost_job_partial_spool_stays_retrievable(ws_store, capsys):
    from ctx.cli import main
    from ctx.jobs import finalize_job, wait_for_done

    ws, store = ws_store
    jid, _ = _orphaned_job(ws_store)
    assert wait_for_done(store, jid, timeout=5)  # adopts the orphan
    _, manifest = finalize_job(ws, store, jid)
    short = manifest["id"].removeprefix("sha256:")[:12]
    assert main(["--workspace", str(ws.root), "get", f"run:{short}#stdout", "--lines", "1:1"]) == 0
    assert "partial-evidence" in capsys.readouterr().out


def test_lost_job_with_kill_marker_keeps_timeout_semantics(ws_store):
    from ctx.jobs import LOST_NOTICE, finalize_job, wait_for_done

    ws, store = ws_store
    jid, jobdir = _orphaned_job(ws_store)
    assert wait_for_done(store, jid, timeout=5)  # adopts the orphan
    (jobdir / "kill").write_bytes(b"")
    digest, manifest = finalize_job(ws, store, jid)
    assert manifest["result"]["timedOut"] is True
    assert LOST_NOTICE not in digest


def test_kill_on_orphaned_running_job_keeps_timeout_semantics(ws_store):
    """kill_job writes the marker before it signals, then adoption turns the
    dead supervisor into 'lost': the kill must still read as a timeout."""
    from ctx.jobs import LOST_NOTICE, kill_job

    ws, store = ws_store
    jid, _ = _orphaned_job(ws_store)
    digest, manifest = kill_job(ws, store, jid, settle_s=5)
    assert manifest["result"]["timedOut"] is True
    assert LOST_NOTICE not in digest


def test_bare_job_query_finalizes_lost_job_and_exits_3(ws_store, capsys):
    """A script polling `ctx job <id>` must not see a crashed job as success."""
    from ctx.cli import main
    from ctx.jobs import LOST_NOTICE

    ws, _ = ws_store
    jid, _ = _orphaned_job(ws_store)
    assert main(["--workspace", str(ws.root), "job", jid]) == 3
    out = capsys.readouterr().out
    assert f"[ctx job:{jid} finalized" in out
    assert out.count(LOST_NOTICE) == 1


def test_announce_names_a_lost_job_honestly(ws_store):
    from ctx import relay
    from ctx.jobs import announce_job, wait_for_done

    ws, store = ws_store
    jid, _ = _orphaned_job(ws_store)
    assert wait_for_done(store, jid, timeout=5)  # adopts the orphan, as the supervisor's exit path does
    published = []
    orig = relay.publish
    relay.publish = lambda *a, **kw: published.append(kw) or []
    try:
        announce_job(ws, store, jid)
    finally:
        relay.publish = orig
    assert published and published[0]["note"].endswith("lost, may have partly run")


def test_orphaned_launching_job_is_failed_with_reason(ws_store):
    from ctx.jobs import _LAUNCHER_PID_NAME, _job_dir, _read_meta, _write_meta, job_status, wait_for_done
    from ctx.jobs import start_job

    ws, store = ws_store
    jid = start_job(ws, store, ["true"])
    assert wait_for_done(store, jid, timeout=15)
    jobdir = _job_dir(store, jid)
    # Rewind to "supervisor died before its first state write".
    meta = _read_meta(jobdir)
    for k in ("pid", "supervisorPid", "startedAt", "exitCode", "signal", "timedOut", "endedAt"):
        meta.pop(k, None)
    meta["state"] = "launching"
    _write_meta(jobdir, meta)
    (jobdir / _LAUNCHER_PID_NAME).write_text(str(_dead_pid()), encoding="ascii")
    assert job_status(store, jid).startswith(f"[ctx job:{jid} failed]")
    assert _read_meta(jobdir)["orphaned_reason"] == "supervisor_gone"


def test_real_supervisor_sigkill_yields_lost(ws_store):
    import os
    import signal

    from ctx.jobs import _job_dir, _read_meta, job_state, start_job

    ws, store = ws_store
    jid = start_job(ws, store, ["sleep", "60"])
    jobdir = _job_dir(store, jid)
    deadline = time.monotonic() + 15
    while _read_meta(jobdir).get("state") != "running" and time.monotonic() < deadline:
        time.sleep(0.05)
    meta = _read_meta(jobdir)
    assert meta["state"] == "running"
    os.kill(meta["supervisorPid"], signal.SIGKILL)
    os.killpg(meta["pid"], signal.SIGKILL)
    deadline = time.monotonic() + 15
    state = job_state(store, jid)
    while state == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        try:  # the supervisor is our child: a zombie still answers kill(pid, 0)
            os.waitpid(meta["supervisorPid"], os.WNOHANG)
        except ChildProcessError:
            pass
        state = job_state(store, jid)
    assert state == "lost"


# ----------------------------------- quiet-time liveness (C28 from fx)
def _live_job(ws_store, *, state="running"):
    """A job dir that reads as live without a real process: the pids are this
    test process's, which is alive for the whole test."""
    import os

    from ctx.jobs import _job_dir, _read_meta, _write_meta, start_job, wait_for_done

    ws, store = ws_store
    jid = start_job(ws, store, ["echo", "live-seed"])
    assert wait_for_done(store, jid, timeout=15)
    jobdir = _job_dir(store, jid)
    meta = _read_meta(jobdir)
    for k in ("exitCode", "signal", "timedOut", "endedAt"):
        meta.pop(k, None)
    meta.update(state=state, pid=os.getpid(), supervisorPid=os.getpid(), startedAt=1_000_000.0)
    _write_meta(jobdir, meta)
    return jid, jobdir


def _stamp(jobdir, t):
    import os

    for name in ("stdout", "stderr"):
        os.utime(jobdir / name, (t, t))


def test_no_quiet_notice_when_fresh(ws_store):
    from ctx.jobs import job_status

    _, store = ws_store
    jid, jobdir = _live_job(ws_store)
    _stamp(jobdir, 2_000_000)
    assert "quiet" not in job_status(store, jid, now=2_000_001.0)


def test_quiet_notice_after_threshold(ws_store):
    from ctx.jobs import _QUIET_NOTICE, job_status

    _, store = ws_store
    jid, jobdir = _live_job(ws_store)
    _stamp(jobdir, 2_000_000)
    status = job_status(store, jid, now=2_000_095.0)
    line = _QUIET_NOTICE.format(n=95)
    assert line.startswith("quiet 95s: ")
    assert status.splitlines()[2] == line  # after header + command lines
    assert len(line.encode()) <= 192
    assert job_status(store, jid, now=2_000_095.0) == status  # deterministic


def test_write_resets_quiet(ws_store):
    import os

    from ctx.jobs import job_status

    _, store = ws_store
    jid, jobdir = _live_job(ws_store)
    _stamp(jobdir, 2_000_000)
    assert "quiet 95s" in job_status(store, jid, now=2_000_095.0)
    with (jobdir / "stdout").open("ab") as fh:
        fh.write(b"x")
    os.utime(jobdir / "stdout", (2_000_090, 2_000_090))  # the write, at t=2_000_090
    assert "quiet" not in job_status(store, jid, now=2_000_095.0)


def test_quiet_ignores_terminal_states(ws_store):
    from ctx.jobs import _read_meta, _write_meta, job_status

    _, store = ws_store
    jid, jobdir = _live_job(ws_store, state="done")
    _stamp(jobdir, 2_000_000)
    assert "quiet" not in job_status(store, jid, now=2_009_999.0)
    meta = _read_meta(jobdir)
    meta.update(state="failed", error="boom")
    _write_meta(jobdir, meta)
    assert "quiet" not in job_status(store, jid, now=2_009_999.0)


def test_quiet_falls_back_to_start_time_without_spool(ws_store):
    from ctx.jobs import _quiet_s

    jid, jobdir = _live_job(ws_store)
    for name in ("stdout", "stderr"):
        (jobdir / name).unlink()
    assert _quiet_s(jobdir, {"state": "running", "startedAt": 1_000.0}, 1_100.9) == 100


def test_capped_capture_has_no_blind_rerun(ws_store):
    from ctx.jobs import _NO_RERUN, job_status

    _, store = ws_store
    jid, jobdir = _live_job(ws_store)
    (jobdir / "stdout.tail").write_bytes(b"tail\n")
    status = job_status(store, jid, now=1_000_001.0)
    assert "capture: capped (stdout)" in status
    assert "exact counts in the final digest" in status
    assert _NO_RERUN in status
    (jobdir / "stdout.tail").unlink()
    assert _NO_RERUN not in job_status(store, jid, now=1_000_001.0)


# ------------------------------------------- review round 3: lost-job honesty
def _make_lost_job(ws_store, *, cap=4096):
    """A job dir shaped like a supervisor killed mid-run: the head spool and
    ring come from the supervisor's own checkpointing spool, never finish()ed."""
    from ctx.jobs import _job_dir, _read_meta, _write_meta, start_job, wait_for_done

    ws, store = ws_store
    jid = start_job(ws, store, ["echo", "lost-seed"])
    assert wait_for_done(store, jid, timeout=15)
    jobdir = _job_dir(store, jid)
    meta = _read_meta(jobdir)
    for k in ("exitCode", "signal", "timedOut", "endedAt", "capture"):
        meta.pop(k, None)
    meta.update(state="running", pid=_dead_pid(), supervisorPid=_dead_pid(), captureCapBytes=cap)
    _write_meta(jobdir, meta)
    return jid, jobdir


def _feed_unfinished(jobdir, name, data: bytes, cap=4096, chunk=700):
    """Write ``data`` through the supervisor's spool class and walk away
    without finish(): what SIGKILL of the supervisor leaves on disk."""
    from ctx.jobs import _CheckpointedSpool

    spool = _CheckpointedSpool(jobdir / name, cap)
    for i in range(0, len(data), chunk):
        spool.write(data[i : i + chunk])
    spool._fh.close()
    if spool._ring:
        spool._ring.close()


def _reference_capture(tmp_path, data: bytes, cap=4096):
    from ctx.capture import CappedSpool

    p = tmp_path / "ref"
    p.mkdir(exist_ok=True)
    spool = CappedSpool(p / "stdout", cap)
    for i in range(0, len(data), 700):
        spool.write(data[i : i + 700])
    block = spool.finish()
    return (p / "stdout").read_bytes(), block


def _lines(n):
    return b"".join(b"line %d\n" % i for i in range(n)) + b"FINAL-LINE-MARKER\n"


def test_lost_capped_job_finalizes_like_a_finished_capped_job(ws_store, tmp_path):
    from ctx.jobs import finalize_job, wait_for_done

    ws, store = ws_store
    jid, jobdir = _make_lost_job(ws_store)
    data = _lines(2000)
    _feed_unfinished(jobdir, "stdout", data)
    assert (jobdir / "stdout.tail").exists()
    assert wait_for_done(store, jid, timeout=5)
    digest, manifest = finalize_job(ws, store, jid)
    want_bytes, want_block = _reference_capture(tmp_path, data)
    assert want_block and want_block["capped"]
    entry = manifest["streams"]["stdout"]
    assert entry["capture"] == want_block  # the usual capped-capture accounting
    assert store.get_blob(entry["blob"].removeprefix("sha256:")) == want_bytes
    assert b"FINAL-LINE-MARKER" in want_bytes  # the tail ring made it into the blob
    assert "output (complete)" not in digest
    assert "outputIncomplete" not in manifest["result"]
    assert "output incomplete" not in digest
    assert digest.count("ctx stopped while this was running") == 1
    assert not list(jobdir.glob(".recover-*"))  # scratch is gone
    again, again_manifest = finalize_job(ws, store, jid)
    assert again == digest and again_manifest["id"] == manifest["id"]


def test_lost_capped_job_unwrapped_ring_keeps_every_byte(ws_store):
    from ctx.jobs import finalize_job, wait_for_done

    ws, store = ws_store
    jid, jobdir = _make_lost_job(ws_store)
    data = _lines(300)[:3200]  # past the 2048-byte head, inside the ring
    _feed_unfinished(jobdir, "stdout", data)
    assert wait_for_done(store, jid, timeout=5)
    _, manifest = finalize_job(ws, store, jid)
    entry = manifest["streams"]["stdout"]
    assert "capture" not in entry  # nothing dropped: same as a finished job
    assert store.get_blob(entry["blob"].removeprefix("sha256:")) == data


@pytest.mark.parametrize("damage", ["no-trailer", "bad-crc", "empty-ring"])
def test_lost_capped_job_with_unusable_ring_says_so(ws_store, damage):
    from ctx.jobs import LOST_NOTICE, finalize_job, wait_for_done

    ws, store = ws_store
    jid, jobdir = _make_lost_job(ws_store)
    _feed_unfinished(jobdir, "stdout", _lines(2000))
    ring = jobdir / "stdout.tail"
    raw = ring.read_bytes()
    if damage == "no-trailer":
        ring.write_bytes(raw[:2048])
    elif damage == "bad-crc":
        ring.write_bytes(raw[:-1] + bytes([raw[-1] ^ 0xFF]))
    else:
        ring.write_bytes(b"")
    assert wait_for_done(store, jid, timeout=5)
    digest, manifest = finalize_job(ws, store, jid)
    assert "output incomplete: capture ring lost with the supervisor (stdout)" in digest
    assert "output (complete)" not in digest
    assert LOST_NOTICE in digest
    assert manifest["result"]["outputIncomplete"] == ["stdout"]
    assert "capture" not in manifest["streams"]["stdout"]


def test_torn_checkpoint_is_not_trusted(ws_store):
    """A kill inside a ring write leaves the dirty record: never assembled."""
    from ctx.jobs import _pack_ring_state, finalize_job, wait_for_done

    ws, store = ws_store
    jid, jobdir = _make_lost_job(ws_store)
    _feed_unfinished(jobdir, "stdout", _lines(2000))
    raw = (jobdir / "stdout.tail").read_bytes()
    (jobdir / "stdout.tail").write_bytes(raw[:2048] + _pack_ring_state(5000, 100, 40, 10, True))
    assert wait_for_done(store, jid, timeout=5)
    digest, _ = finalize_job(ws, store, jid)
    assert "output incomplete: capture ring lost" in digest
    assert "output (complete)" not in digest


def test_supervisor_leaves_a_ring_the_finalizer_can_rebuild(tmp_path, monkeypatch):
    """End to end: a real supervisor, SIGKILLed mid-run with a capped stream."""
    import signal

    from ctx.jobs import _job_dir, _read_meta, finalize_job, start_job, wait_for_done
    from ctx.store import Store
    from ctx.workspace import resolve_workspace

    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    d = tmp_path / "proj"
    d.mkdir()
    (d / "ctx.toml").write_text("version = 1\n[store]\nmax_capture_bytes = 4096\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "."], cwd=d, check=True)
    ws = resolve_workspace(str(d))
    store = Store(ws.workspace_id)
    script = (
        "import sys,time\n"
        "for i in range(2000): print('line', i)\n"
        "print('FINAL-LINE-MARKER'); sys.stdout.flush(); time.sleep(300)\n"
    )
    jid = start_job(ws, store, [sys.executable, "-c", script])
    jobdir = _job_dir(store, jid)
    deadline = time.monotonic() + 30
    ring = jobdir / "stdout.tail"
    while time.monotonic() < deadline:
        if ring.exists() and b"FINAL-LINE-MARKER" in ring.read_bytes():
            break
        time.sleep(0.05)
    else:
        pytest.fail("job never produced its tail")
    meta = _read_meta(jobdir)
    os.kill(meta["supervisorPid"], signal.SIGKILL)
    os.killpg(meta["pid"], signal.SIGKILL)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(meta["pid"], 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    assert wait_for_done(store, jid, timeout=15)
    digest, manifest = finalize_job(ws, store, jid)
    entry = manifest["streams"]["stdout"]
    assert entry["capture"]["capped"] is True and entry["capture"]["droppedBytes"] > 0
    blob = store.get_blob(entry["blob"].removeprefix("sha256:"))
    assert blob.rstrip().endswith(b"FINAL-LINE-MARKER")
    assert "output (complete)" not in digest
    assert "output incomplete" not in digest


def test_kill_on_already_lost_job_does_not_fabricate_a_timeout(ws_store):
    from ctx.jobs import LOST_NOTICE, kill_job, wait_for_done

    ws, store = ws_store
    jid, jobdir = _orphaned_job(ws_store)
    assert wait_for_done(store, jid, timeout=5)  # adopted: lost, no kill marker yet
    assert not (jobdir / "kill").exists()
    digest, manifest = kill_job(ws, store, jid, settle_s=5)
    assert not (jobdir / "kill").exists()
    assert manifest["result"]["timedOut"] is False
    assert LOST_NOTICE in digest
    assert "timed out" not in digest


def test_pid_alive_reaps_an_unwaited_child():
    """A child that exited without being waited for is a zombie: os.kill(pid, 0)
    still succeeds on it, but it is not alive."""
    from ctx.jobs import _pid_alive

    p = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        deadline = time.monotonic() + 10
        while _pid_alive(p.pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _pid_alive(p.pid) is False
    finally:
        p.wait()
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert _pid_alive(live.pid) is True
    finally:
        live.kill()
        live.wait()
    assert _pid_alive(None) is False and _pid_alive(0) is False and _pid_alive(-1) is False


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs /proc")
def test_pid_alive_sees_a_zombie_that_is_not_our_child():
    from ctx.jobs import _pid_alive

    code = (
        "import subprocess,sys,time\n"
        "p = subprocess.Popen(['true'])\n"
        "print(p.pid, flush=True)\n"
        "time.sleep(30)\n"  # never waits: the grandchild stays a zombie
    )
    parent = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        zpid = int(parent.stdout.readline())
        deadline = time.monotonic() + 10
        while _pid_alive(zpid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert _pid_alive(zpid) is False
        os.kill(zpid, 0)  # the OS still says it exists: that is the bug being guarded
    finally:
        parent.kill()
        parent.wait()


def test_lost_job_digest_status_is_explicit(ws_store):
    from ctx.jobs import finalize_job, wait_for_done

    ws, store = ws_store
    jid, _ = _orphaned_job(ws_store)
    assert wait_for_done(store, jid, timeout=5)
    digest, manifest = finalize_job(ws, store, jid)
    assert "signal None" not in digest
    assert "lost (ctx stopped supervising it)" in digest
    assert "outputIncomplete" not in manifest["result"]  # non-capped loss: manifest unchanged


def test_result_status_helper():
    from ctx.digest.base import LOST_STATUS, result_status

    assert result_status({"exitCode": None, "signal": None, "timedOut": False}) == LOST_STATUS
    assert result_status({"exitCode": 0, "signal": None, "timedOut": False}) == "exit 0"
    assert result_status({"exitCode": None, "signal": "SIGKILL", "timedOut": True}) == "signal SIGKILL · timed out"
    assert result_status({"exitCode": None, "signal": None, "timedOut": True}) == "timed out"
