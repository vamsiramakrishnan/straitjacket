"""Crash safety and single-writer guarantees for lossless rescue state.

Gate: a kill -9 at any point of a save never loses a frozen block id (stubs
already sent to the model depend on them), a damaged rescue.json is moved
aside and reported (never a silent reset), and a second live proxy on the same
state dir is observe-only. Offline: stdlib + pytest, no model, no binaries."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import ctx

_SRC = str(Path(ctx.__file__).resolve().parent.parent)

# (what, nth call, before|after) injected during the SECOND epoch's save, whose
# order is: open(last_good.tmp) fsync replace(last_good) open(rescue.tmp) fsync
# replace(rescue) fsync(dir).
_KILL_POINTS = [
    ("open", 1, "before"),    # before the last_good copy
    ("fsync", 1, "before"),   # last_good tmp written, not synced
    ("replace", 1, "before"),  # last_good tmp durable, not yet renamed
    ("replace", 1, "after"),  # last_good renamed, rescue.json still the old epoch
    ("open", 2, "before"),    # before the rescue.json tmp write
    ("fsync", 2, "before"),   # rescue.json tmp written, not synced
    ("replace", 2, "before"),  # rescue.json tmp durable, not yet renamed
    ("replace", 2, "after"),  # new rescue.json in place, directory not synced
    ("fsync", 3, "before"),   # directory fsync
]

_CHILD = r"""
import builtins, json, os, sys
from pathlib import Path
from ctx.rescue import RescueState

state, what, nth, when = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), sys.argv[4]

def transcript(n, big=3000):
    msgs = [{"role": "user", "content": "task"}]
    for i in range(n):
        # results 0 and 1 read the same file: 0 is superseded by 1 -> a result note
        name, inp = ("Read", {"file_path": "/w/a.py"}) if i < 2 else ("Bash", {})
        msgs.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": f"t{i}", "name": name, "input": inp}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"r{i}-" + "x" * big}]})
    return json.dumps({"messages": msgs}).encode()

rs = RescueState(state, threshold_pct=70, keep_recent=2, min_block_bytes=1024)
rs.maybe_rescue(transcript(5), 80.0)  # epoch 1, unpatched

seen = {"open": 0, "fsync": 0, "replace": 0}
def hit(kind, w):
    seen[kind] += 1
    if kind == what and seen[kind] == nth and w == when:
        os._exit(137)

real_open, real_fsync, real_replace = builtins.open, os.fsync, os.replace
def p_open(file, mode="r", *a, **k):
    if "w" in mode and str(file).endswith(".tmp"):
        hit("open", "before")
    return real_open(file, mode, *a, **k)
def p_fsync(fd):
    hit("fsync", "before")
    return real_fsync(fd)
def p_replace(src, dst):
    hit("replace", "before")
    real_replace(src, dst)
    if what == "replace" and seen["replace"] == nth and when == "after":
        os._exit(137)
builtins.open, os.fsync, os.replace = p_open, p_fsync, p_replace
rs.maybe_rescue(transcript(8), 80.0)  # epoch 2 -> save runs under injection
print("completed")
"""


def _run_child(state, what, nth, when):
    env = dict(os.environ, PYTHONPATH=_SRC + os.pathsep + os.environ.get("PYTHONPATH", ""))
    return subprocess.run(
        [sys.executable, "-c", _CHILD, str(state), what, str(nth), when],
        capture_output=True, text=True, env=env, timeout=60,
    )


def _transcript(n, big=3000):
    msgs = [{"role": "user", "content": "task"}]
    for i in range(n):
        name, inp = ("Read", {"file_path": "/w/a.py"}) if i < 2 else ("Bash", {})
        msgs.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": f"t{i}", "name": name, "input": inp}]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"r{i}-" + "x" * big}]})
    return json.dumps({"messages": msgs}).encode()


@pytest.mark.skipif(os.name != "posix", reason="os._exit kill injection is exercised on POSIX")
@pytest.mark.parametrize("what,nth,when", _KILL_POINTS)
def test_kill_at_every_save_point_never_loses_a_frozen_block(tmp_path, what, nth, when):
    from ctx.rescue import RescueState

    proc = _run_child(tmp_path, what, nth, when)
    assert proc.returncode == 137, (proc.returncode, proc.stdout, proc.stderr)  # the point was reached

    epoch1 = {"t0", "t1", "t2"}  # 5 results, keep_recent=2
    # The notes epoch 1 froze, captured from an uninterrupted in-process run.
    ref_dir = tmp_path / "ref"
    ref = RescueState(ref_dir, threshold_pct=70, keep_recent=2, min_block_bytes=1024)
    ref.maybe_rescue(_transcript(5), 80.0)
    epoch1_notes = dict(ref._result_notes)
    assert epoch1_notes.get("t0", "").startswith("superseded_read:")  # fixture really yields a note

    reloaded = RescueState(tmp_path, threshold_pct=70, keep_recent=2, min_block_bytes=1024)
    assert set(reloaded._elide_ids) >= epoch1
    assert {o: reloaded._result_notes.get(o) for o in epoch1_notes} == epoch1_notes
    assert reloaded.degraded_reason in (None, "rescue_state_recovered")
    assert not reloaded.observe_only  # the dead child's lock died with it


def _state(tmp_path, **kw):
    from ctx.rescue import RescueState

    return RescueState(tmp_path, threshold_pct=70, keep_recent=2, min_block_bytes=1024, **kw)


def _two_epochs(tmp_path):
    rs = _state(tmp_path)
    rs.maybe_rescue(_transcript(5), 80.0)
    rs.maybe_rescue(_transcript(8), 80.0)
    return rs


def test_save_keeps_previous_generation_as_last_good(tmp_path):
    rs = _two_epochs(tmp_path)
    good = json.loads((tmp_path / "rescue.last_good.json").read_text())
    now = json.loads((tmp_path / "rescue.json").read_text())
    assert good["epochs"] == 1 and now["epochs"] == 2
    assert good["elide_ids"] == {"t0": 1, "t1": 1, "t2": 1}
    assert now["elide_ids"] == {"t0": 1, "t1": 1, "t2": 1, "t3": 2, "t4": 2, "t5": 2}
    assert "elide" not in now  # the position sets an older ctx wrote are gone
    assert rs.degraded_reason is None


def test_truncated_rescue_json_falls_back_to_last_good_and_is_reported(tmp_path, capsys):
    _two_epochs(tmp_path).close()
    (tmp_path / "rescue.json").write_text('{"epochs": 2, "elide_ids": {"t0": 1', encoding="utf-8")
    rs = _state(tmp_path)
    assert rs.degraded_reason == "rescue_state_recovered"
    assert set(rs._elide_ids) == {"t0", "t1", "t2"}  # last good generation, not an empty reset
    assert (tmp_path / "rescue.json.corrupt").read_text().startswith('{"epochs": 2')
    assert "rescue_state_recovered" in capsys.readouterr().err


def test_both_files_corrupt_is_a_named_reset_not_a_silent_one(tmp_path, capsys):
    _two_epochs(tmp_path).close()
    (tmp_path / "rescue.json").write_text("{nope", encoding="utf-8")
    (tmp_path / "rescue.last_good.json").write_text("[1, 2", encoding="utf-8")
    rs = _state(tmp_path)
    assert rs.degraded_reason == "rescue_state_reset"
    assert rs._elide_ids == {} and rs._epochs == 0
    assert (tmp_path / "rescue.json.corrupt").is_file()
    assert "rescue_state_reset" in capsys.readouterr().err


def test_non_object_json_is_treated_as_corrupt(tmp_path):
    (tmp_path / "rescue.json").write_text("[1, 2, 3]", encoding="utf-8")
    rs = _state(tmp_path)
    assert rs.degraded_reason == "rescue_state_reset"
    assert (tmp_path / "rescue.json.corrupt").is_file()


def test_missing_current_file_with_backup_recovers(tmp_path):
    _two_epochs(tmp_path).close()
    (tmp_path / "rescue.json").unlink()
    rs = _state(tmp_path)
    assert rs.degraded_reason == "rescue_state_recovered"
    assert set(rs._elide_ids) == {"t0", "t1", "t2"}


def test_fresh_state_dir_is_not_degraded(tmp_path):
    assert _state(tmp_path).degraded_reason is None


def test_save_failure_is_named_and_memory_stays_authoritative(tmp_path, monkeypatch, capsys):
    rs = _state(tmp_path)

    real_replace = os.replace

    def boom(src, dst):
        if str(dst).endswith(".json"):  # state files only; elided blobs still land
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    out, n = rs.maybe_rescue(_transcript(5), 80.0)
    assert n == 3 and set(rs._elide_ids) == {"t0", "t1", "t2"}
    assert rs.degraded_reason is not None and "rescue_state_save_failed" in rs.degraded_reason
    assert "rescue_state_save_failed" in capsys.readouterr().err
    assert not list(tmp_path.glob("*.tmp"))  # no stray temp file left behind


def test_second_writer_on_one_state_dir_is_observe_only(tmp_path):
    pytest.importorskip("fcntl")
    first = _state(tmp_path)
    second = _state(tmp_path)  # flock is per open file description: conflicts in-process too
    assert not first.observe_only and second.observe_only

    body = _transcript(5)
    out, n = second.maybe_rescue(body, 99.0)
    assert out == body and n == 0
    assert not (tmp_path / "rescue.json").exists()  # observe-only never persists
    assert second.last_stats == {"skipped_not_smaller": 0, "store_errors": 0}

    out, n = first.maybe_rescue(body, 99.0)
    assert n == 3

    first.close()  # lock released: the next instance becomes the writer
    third = _state(tmp_path)
    assert not third.observe_only and set(third._elide_ids) == {"t0", "t1", "t2"}


def test_observe_only_does_not_quarantine_the_writers_files(tmp_path):
    pytest.importorskip("fcntl")
    first = _state(tmp_path)
    (tmp_path / "rescue.json").write_text("{bad", encoding="utf-8")
    second = _state(tmp_path)
    assert second.observe_only
    assert (tmp_path / "rescue.json").read_text() == "{bad"
    assert not (tmp_path / "rescue.json.corrupt").exists()
    first.close()


def test_missing_fcntl_degrades_explicitly(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "fcntl", None)  # `import fcntl` -> ImportError
    rs = _state(tmp_path)
    assert rs.observe_only is False
    assert rs.degraded_reason == "rescue_lock_unavailable"
    assert "rescue_lock_unavailable" in capsys.readouterr().err
    out, n = rs.maybe_rescue(_transcript(5), 80.0)
    assert n == 3  # still rescues, just without the exclusion guarantee


def test_rescue_json_is_deterministic(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        _two_epochs(d).close()
    for name in ("rescue.json", "rescue.last_good.json"):
        assert (a / name).read_bytes() == (b / name).read_bytes()


def test_hook_import_does_not_pull_in_fcntl_or_rescue():
    code = "import sys, ctx.hook; print('fcntl' in sys.modules, 'ctx.rescue' in sys.modules)"
    env = dict(os.environ, PYTHONPATH=_SRC)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60)
    assert out.stdout.split() == ["False", "False"], out.stderr


# ---------------------------------------------------------- proxy-facing wire
def _wire_record(tmp_path, req_obs):
    from ctx.proxy import _Observer

    tmp_path.mkdir(parents=True, exist_ok=True)
    obs = _Observer(tmp_path, "ws")
    obs.record(path="/v1/messages", status=200, req_obs=req_obs, usage={}, beta_1m_header=False)
    return (tmp_path / "wire.jsonl").read_text()


def test_wire_omits_rescue_counters_unless_nonzero(tmp_path):
    base = {"req_bytes": 10, "messages": 1, "model": "m"}
    plain = _wire_record(tmp_path / "a", dict(base))
    zeros = _wire_record(tmp_path / "b", dict(base, rescue_skipped=0, store_errors=0))
    assert plain == zeros  # byte-identical when nothing happens
    rec = json.loads(_wire_record(tmp_path / "c", dict(base, rescue_skipped=2, store_errors=3)))
    assert rec["rescue_skipped"] == 2 and rec["store_errors"] == 3
    assert "rescue_skipped" not in json.loads(plain) and "store_errors" not in json.loads(plain)


def test_make_server_announces_observe_only_rescue(tmp_path, capsys):
    pytest.importorskip("fcntl")
    from ctx.proxy import _make_server

    first = _make_server(0, "http://127.0.0.1:1", tmp_path, "ws", rescue_pct=70.0)
    second = _make_server(0, "http://127.0.0.1:1", tmp_path, "ws", rescue_pct=70.0)
    try:
        assert not first.ctx_rescue.observe_only and second.ctx_rescue.observe_only
        assert "rescue DISABLED (observe-only)" in capsys.readouterr().err
    finally:
        first.server_close()
        second.server_close()


def test_proxy_discloses_skipped_blocks_on_the_wire(tmp_path):
    """End to end: a block whose stub would not be smaller is left verbatim, and
    the wire record says so (and only then)."""
    import http.client
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from ctx.proxy import _make_server

    class _Up(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.server.captured.append(body)
            resp = json.dumps({"model": "claude-sonnet-4-5",
                               "usage": {"input_tokens": 150_000, "output_tokens": 5}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    up = ThreadingHTTPServer(("127.0.0.1", 0), _Up)
    up.captured = []
    threading.Thread(target=up.serve_forever, daemon=True).start()
    state = tmp_path / "state"
    srv = _make_server(0, f"http://127.0.0.1:{up.server_address[1]}", state, "ws", rescue_pct=70.0)
    srv.ctx_rescue.keep_recent = 1
    srv.ctx_rescue.min_block_bytes = 10  # let tiny blocks into the epoch so the guard has work
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        body = json.dumps({"model": "claude-sonnet-4-5", "messages": json.loads(_transcript(5, big=40))["messages"]}).encode()

        def post():
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            conn.request("POST", "/v1/messages", body=body,
                         headers={"Content-Type": "application/json", "Content-Length": str(len(body))})
            conn.getresponse().read()
            conn.close()

        def wait(pred):
            end = time.monotonic() + 5
            while time.monotonic() < end:
                if pred():
                    return True
                time.sleep(0.02)
            return False

        post()
        assert wait(lambda: (state / "window.json").is_file())
        post()  # epoch opens; every candidate block is tiny, so the guard skips them all
        assert json.loads(up.captured[1]) == json.loads(body)
        assert wait(lambda: len((state / "wire.jsonl").read_text().splitlines()) >= 2 if (state / "wire.jsonl").is_file() else False)
        first, second = [json.loads(x) for x in (state / "wire.jsonl").read_text().splitlines()[:2]]
        assert "rescue_skipped" not in first and "store_errors" not in first
        assert second["rescue_skipped"] > 0 and "rescued" not in second
    finally:
        srv.shutdown(); srv.server_close(); up.shutdown(); up.server_close()


def test_degrade_prints_one_stderr_line_per_reason(tmp_path, capsys):
    rs = _state(tmp_path)
    rs._degrade("rescue_state_save_failed", "ENOSPC")
    rs._degrade("rescue_state_save_failed", "ENOSPC")
    rs._degrade("rescue_state_save_failed", "ENOSPC")
    err = capsys.readouterr().err
    assert err.count("rescue_state_save_failed") == 1
    assert rs.degraded_reason == "rescue_state_save_failed"



# ------------------------------------------------- archive write failures / durability
def _fail_archive_writes(monkeypatch, exc):
    """Make every blob rename under elided/ raise ``exc`` (state files still land)."""
    real_replace = os.replace

    def boom(src, dst):
        if Path(dst).parent.name == "elided":
            raise exc
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom)
    return real_replace


def test_archive_write_failure_is_a_named_degradation_and_fails_closed(tmp_path, monkeypatch, capsys):
    rs = _state(tmp_path)
    body = _transcript(5)
    real_replace = _fail_archive_writes(monkeypatch, OSError(28, "No space left on device"))

    out, n = rs.maybe_rescue(body, 80.0)
    assert out == body and n == 0  # fail closed: the unelided body goes upstream
    assert rs.degraded_reason == "rescue_archive_write_failed"
    assert rs.last_stats["archive_errors"] == 1
    first_err = capsys.readouterr().err
    assert first_err.count("rescue_archive_write_failed") == 1 and "ENOSPC" in first_err
    assert not list((tmp_path / "elided").glob(".*.tmp"))  # the failed write cleaned up

    out, n = rs.maybe_rescue(body, 80.0)  # a second failure: counted, but no second stderr line
    assert out == body and n == 0
    assert rs.last_stats["archive_errors"] == 1  # per-call counter, reset each request
    assert rs.degraded_reason == "rescue_archive_write_failed"
    assert capsys.readouterr().err == ""

    monkeypatch.setattr(os, "replace", real_replace)  # disk recovered: rescue resumes
    out, n = rs.maybe_rescue(body, 80.0)
    assert n == 3 and "archive_errors" not in rs.last_stats


def test_archive_dir_unwritable_is_named_not_silent(tmp_path, capsys):
    rs = _state(tmp_path)
    (tmp_path / "elided").write_text("a file where the directory should be")
    body = _transcript(5)
    out, n = rs.maybe_rescue(body, 80.0)
    assert out == body and n == 0
    assert rs.degraded_reason == "rescue_archive_write_failed"
    assert rs.last_stats["archive_errors"] == 1
    assert capsys.readouterr().err.count("rescue_archive_write_failed") == 1


def test_wire_emits_archive_errors_only_when_nonzero(tmp_path):
    base = {"req_bytes": 10, "messages": 1, "model": "m"}
    plain = _wire_record(tmp_path / "a", dict(base))
    zero = _wire_record(tmp_path / "b", dict(base, archive_errors=0))
    assert plain == zero
    rec = json.loads(_wire_record(tmp_path / "c", dict(base, archive_errors=2)))
    assert rec["archive_errors"] == 2 and "archive_errors" not in json.loads(plain)


@pytest.mark.skipif(os.name != "posix", reason="directory fsync is POSIX only")
def test_blob_rename_is_followed_by_an_elided_dir_fsync(tmp_path, monkeypatch):
    import ctx.rescue as rescue

    events = []
    real_replace, real_fsync_dir = os.replace, rescue._fsync_dir

    def replace(src, dst):
        real_replace(src, dst)
        if Path(dst).parent.name == "elided":
            events.append("replace")

    def fsync_dir(directory):
        events.append(("fsync_dir", Path(directory).name))
        real_fsync_dir(directory)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(rescue, "_fsync_dir", fsync_dir)
    rescue._write_blob_atomic(tmp_path / "elided", tmp_path / "elided" / "abc.txt", "abc", b"payload")
    assert events == ["replace", ("fsync_dir", "elided")]
    assert (tmp_path / "elided" / "abc.txt").read_bytes() == b"payload"


@pytest.mark.skipif(os.name != "posix", reason="directory fsync is POSIX only")
def test_elided_dir_fsync_failure_is_best_effort(tmp_path, monkeypatch):
    import ctx.rescue as rescue

    def no_fsync(fd):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(os, "fsync", no_fsync)
    rescue._fsync_dir(tmp_path)  # must not raise


def _plant_stale_tmps(state):
    elided = state / "elided"
    elided.mkdir(parents=True, exist_ok=True)
    stale = [elided / f".{'a' * 64}.999999.1.tmp", elided / f".{'b' * 64}.999998.7.tmp"]
    for p in stale:
        p.write_bytes(b"x" * 4096)
    keep = elided / f"{'c' * 64}.txt"  # a real blob and a non-matching hidden file stay
    keep.write_bytes(b"real")
    other = elided / ".notes"
    other.write_bytes(b"keep")
    # hidden *.tmp names not shaped like our writer's (e.g. another tool's) stay
    foreign = elided / ".scratch.tmp"
    foreign.write_bytes(b"keep")
    return stale, [keep, other, foreign]


def test_writer_startup_sweeps_stale_blob_tmps(tmp_path):
    pytest.importorskip("fcntl")
    stale, keep = _plant_stale_tmps(tmp_path)
    rs = _state(tmp_path)
    assert not rs.observe_only
    assert not any(p.exists() for p in stale)
    assert all(p.exists() for p in keep)


def test_observe_only_instance_never_sweeps(tmp_path):
    pytest.importorskip("fcntl")
    writer = _state(tmp_path)
    stale, keep = _plant_stale_tmps(tmp_path)  # a live writer might own these
    second = _state(tmp_path)
    assert second.observe_only
    assert all(p.exists() for p in stale + keep)
    writer.close()
    third = _state(tmp_path)  # the new lock holder may sweep
    assert not third.observe_only
    assert not any(p.exists() for p in stale) and all(p.exists() for p in keep)


def test_sweep_without_an_elided_dir_is_a_noop(tmp_path):
    _state(tmp_path)
    assert not (tmp_path / "elided").exists()


@pytest.mark.skipif(os.name != "posix", reason="directory fsync is POSIX only")
def test_an_epoch_fsyncs_every_blob_before_its_rename_and_the_dir_once_after(tmp_path, monkeypatch):
    import threading

    import ctx.rescue as rescue

    events, lock = [], threading.Lock()
    real_replace, real_fsync, real_fsync_dir = os.replace, os.fsync, rescue._fsync_dir

    def replace(src, dst):
        real_replace(src, dst)
        if Path(dst).parent.name == "elided":
            with lock:
                events.append(("replace", Path(src).name.split(".")[1]))

    def fsync(fd):
        name = os.readlink(f"/proc/self/fd/{fd}") if os.path.exists("/proc/self/fd") else ""
        real_fsync(fd)
        if ".tmp" in name:
            with lock:
                events.append(("fsync", Path(name).name.split(".")[1]))

    def fsync_dir(directory):
        with lock:
            events.append(("fsync_dir", Path(directory).name))
        real_fsync_dir(directory)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(rescue, "_fsync_dir", fsync_dir)
    rs = _state(tmp_path)
    _, n = rs.maybe_rescue(_transcript(8), 80.0)
    assert n == 6
    blob_events = [e for e in events if e != ("fsync_dir", tmp_path.name)]
    renames = [sha for kind, sha in blob_events if kind == "replace"]
    assert len(renames) == 6
    if os.path.exists("/proc/self/fd"):
        for sha in renames:  # each blob's data is durable before its rename
            assert blob_events.index(("fsync", sha)) < blob_events.index(("replace", sha))
    dir_syncs = [e for e in blob_events if e[0] == "fsync_dir"]
    assert dir_syncs == [("fsync_dir", "elided")]  # once per epoch, not once per blob
    assert blob_events[-1] == ("fsync_dir", "elided")  # after every rename
    for sha in renames:
        assert (tmp_path / "elided" / f"{sha}.txt").is_file()


def _counting_sha256(monkeypatch, rescue):
    import hashlib

    hashed = []
    real_sha256 = hashlib.sha256

    def counting_sha256(data=b""):
        hashed.append(len(data))
        return real_sha256(data)

    monkeypatch.setattr(rescue.hashlib, "sha256", counting_sha256)
    return hashed


def test_a_verified_blob_is_not_rehashed_once_its_identity_settles(tmp_path, monkeypatch):
    import hashlib
    import time

    import ctx.rescue as rescue

    raw = b"payload " * 512
    sha = hashlib.sha256(raw).hexdigest()
    path = tmp_path / f"{sha}.txt"
    path.write_bytes(raw)
    rescue._VERIFIED_BLOBS.clear()
    hashed = _counting_sha256(monkeypatch, rescue)
    real_now = time.time_ns

    def check():
        found = rescue._check_blob(path, sha, raw)
        if found is not None and found.entry is not None:
            rescue._remember_blob(path, found.entry)
        return found

    # Just written: the timestamps cannot yet tell a same-tick rewrite apart,
    # so every check hashes, however often it runs.
    assert check() is not None and len(hashed) == 1
    assert check() is not None and len(hashed) == 2
    # Checked again well after the last change: hashed once more, then trusted.
    monkeypatch.setattr(rescue.time, "time_ns", lambda: real_now() + 10 * 10**9)
    assert check() is not None and len(hashed) == 3
    found = check()
    assert found == rescue._BlobCheck(None, True) and len(hashed) == 3
    # Same size, different bytes, written in place: the identity changes and
    # the full check comes back and catches it.
    path.write_bytes(b"X" * len(raw))
    os.utime(path, ns=(1, 1))
    assert check() is None and len(hashed) == 4
    path.unlink()
    assert check() is None


def test_a_same_tick_rewrite_on_a_coarse_timestamp_fs_is_still_repaired(tmp_path, monkeypatch):
    """On a 1 s or 2 s timestamp filesystem an in-place rewrite of the same
    size can keep every stat field. Such an identity is trusted only once its
    timestamps are 2 s older than the entry, so the rewrite is still caught."""
    import hashlib

    import ctx.rescue as rescue

    whole = 1_700_000_000 * 10**9  # a timestamp on a whole second

    def coarse_identity(st):
        return (st.st_dev, st.st_ino, st.st_size, whole, whole)

    clock = [whole + 1_500_000_000]  # 1.5 s after the last change: within the margin
    monkeypatch.setattr(rescue, "_blob_identity", coarse_identity)
    monkeypatch.setattr(rescue.time, "time_ns", lambda: clock[0])
    rescue._VERIFIED_BLOBS.clear()
    raw = b"verbatim tool output " * 200
    sha = hashlib.sha256(raw).hexdigest()
    edir = tmp_path / "elided"
    rescue._persist_elided_bytes(edir, sha, "txt", raw)
    path = edir / f"{sha}.txt"
    assert str(path) in rescue._VERIFIED_BLOBS
    with open(path, "r+b") as fh:  # same size, same inode, identity unchanged
        fh.write(b"y" * len(raw))
    rescue._persist_elided_bytes(edir, sha, "txt", raw)
    assert path.read_bytes() == raw
    # Settled (3 s on): a later check trusts the entry it made after hashing.
    clock[0] = whole + 3_000_000_000
    hashed = _counting_sha256(monkeypatch, rescue)
    rescue._persist_elided_bytes(edir, sha, "txt", raw)
    rescue._persist_elided_bytes(edir, sha, "txt", raw)
    assert len(hashed) == 1


@pytest.mark.skipif(os.name != "posix", reason="directory fsync is POSIX only")
def test_a_blob_found_intact_by_hashing_gets_a_dir_fsync_before_its_stub(tmp_path, monkeypatch):
    """Another request may have renamed the blob and not yet fsynced elided/;
    a stub for it must still wait for a directory fsync. Once a memo entry
    proves an earlier fsync covered it, no further fsync is needed."""
    import hashlib

    import ctx.rescue as rescue

    edir = tmp_path / "elided"
    edir.mkdir(mode=0o700)
    raw = b"another request archived this " * 100
    sha = hashlib.sha256(raw).hexdigest()
    (edir / f"{sha}.txt").write_bytes(raw)  # renamed by someone else, never dir-fsynced here
    rescue._VERIFIED_BLOBS.clear()
    synced = []
    real_fsync_dir = rescue._fsync_dir
    monkeypatch.setattr(rescue, "_fsync_dir", lambda d: (synced.append(Path(d).name), real_fsync_dir(d)))
    messages = [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": raw.decode()}]}]
    _, n = rescue.apply_elision(messages, {0}, tmp_path)
    assert n == 1 and synced == ["elided"]
    _, n = rescue.apply_elision(messages, {0}, tmp_path)
    assert n == 1 and synced == ["elided"]  # the memo entry was made after that fsync


def _blobs(edir, count, size=512):
    import hashlib

    out = []
    for i in range(count):
        raw = (f"blob {i} ".encode() * size)[:size]
        sha = hashlib.sha256(raw).hexdigest()
        out.append((edir, edir / f"{sha}.txt", sha, raw))
    return out


@pytest.mark.skipif(os.name != "posix", reason="directory fsync is POSIX only")
def test_a_failed_rename_cleans_up_and_fsyncs_the_renames_already_made(tmp_path, monkeypatch):
    import ctx.rescue as rescue

    edir = tmp_path / "elided"
    items = _blobs(edir, 4)
    real_replace, calls, synced = os.replace, [], []

    def replace(src, dst):
        calls.append(dst)
        if len(calls) == 3:
            raise OSError(28, "No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(rescue, "_fsync_dir", lambda d: synced.append(Path(d).name))
    batch = rescue._BlobBatch()
    for item in items:
        batch.add(*item)
    with pytest.raises(OSError):
        batch.flush()
    assert synced == ["elided"]  # the two renames that happened are covered
    assert not list(edir.glob(".*.tmp"))
    assert sorted(p.name for p in edir.iterdir()) == sorted(Path(c).name for c in calls[:2])


def test_a_failing_close_is_never_retried(tmp_path, monkeypatch):
    """close(2) releases the descriptor even when it reports an error, so a
    second close could hit a descriptor another thread has just opened."""
    import ctx.rescue as rescue

    real_close, closes = os.close, []

    def close(fd):
        closes.append(fd)
        real_close(fd)
        raise OSError(5, "Input/output error")

    edir = tmp_path / "elided"
    edir.mkdir()
    (edir_item,) = _blobs(edir, 1)
    monkeypatch.setattr(os, "close", close)
    with pytest.raises(OSError):
        rescue._stage_blob(*edir_item, "1.2.0")
    monkeypatch.setattr(os, "close", real_close)
    assert len(closes) == 1 and not list(edir.glob(".*.tmp"))


def test_blobs_are_written_without_threads_when_none_can_start(tmp_path, monkeypatch):
    import concurrent.futures

    import ctx.rescue as rescue

    def no_thread(self, *a, **k):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(concurrent.futures.ThreadPoolExecutor, "submit", no_thread)
    edir = tmp_path / "elided"
    items = _blobs(edir, 5)
    batch = rescue._BlobBatch()
    for item in items:
        batch.add(*item)
    batch.flush()
    for _, path, _, raw in items:
        assert path.read_bytes() == raw
    assert not list(edir.glob(".*.tmp"))


def test_a_flush_holds_at_most_one_descriptor_per_worker(tmp_path, monkeypatch):
    import threading

    import ctx.rescue as rescue

    real_open, real_close = os.open, os.close
    lock, live, peak = threading.Lock(), set(), [0]

    def tracking_open(path, flags, mode=0o777, **kw):
        fd = real_open(path, flags, mode, **kw)
        if str(path).endswith(".tmp"):
            with lock:
                live.add(fd)
                peak[0] = max(peak[0], len(live))
        return fd

    def tracking_close(fd):
        with lock:
            live.discard(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "close", tracking_close)
    edir = tmp_path / "elided"
    items = _blobs(edir, 40)
    batch = rescue._BlobBatch()
    for item in items:
        batch.add(*item)
    batch.flush()
    assert 1 <= peak[0] <= rescue._BLOB_WRITE_WORKERS
    assert all(path.read_bytes() == raw for _, path, _, raw in items)


def test_identical_bytes_archived_as_result_and_edit_input_both_land(tmp_path):
    import hashlib

    from ctx.rescue import _BlobBatch

    raw = b'{"x": 1}' * 100
    sha = hashlib.sha256(raw).hexdigest()
    batch = _BlobBatch()
    edir = tmp_path / "elided"
    batch.add(edir, edir / f"{sha}.txt", sha, raw)
    batch.add(edir, edir / f"{sha}.json", sha, raw)
    batch.flush()
    assert (edir / f"{sha}.txt").read_bytes() == raw == (edir / f"{sha}.json").read_bytes()
    assert not list(edir.glob(".*.tmp"))
