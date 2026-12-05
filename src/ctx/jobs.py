"""Long-runner backgrounding: `ctx run --bg[-after T]`, `ctx job`, `ctx jobs`.

When a process outlives its foreground patience window it is backgrounded:
its output only ever exists as spool files under the store's audit area
(outside the repository), and the transcript gets a bounded status line plus
a job handle. Finalization turns the spools into ordinary content-addressed
stream blobs plus a REAL ``ctx.invocation/v1`` run manifest — `ctx search
run:<id> ...` and `ctx get run:<id>#stdout --lines A:B` work identically to
a foreground capture.

Architecture: EVERY --bg / --bg-after run starts under a small detached
supervisor process (``python -m ctx job _supervise <jobdir>``,
start_new_session) that spools the child's stdout/stderr and records state
transitions atomically (temp+rename, the store._atomic_write pattern). The
foreground ``ctx run`` merely polls the job directory: child done within
the window → finalize and print the normal digest, byte-identical to a
plain foreground run; still running → bounded status + handle, exit 0.
The supervisor survives the foreground process exiting — that is the point.

Determinism: the finalized manifest is a pure function of captured bytes +
normalized invocation (argv, shell flag, cwd, worktree state) + digest
policy. Job ids, pids, and timestamps are OPERATIONAL identity only — they
live in meta.json and the jobs listing, and never enter the manifest or the
digest body (identical bytes + argv ⇒ identical manifest id).

Single-writer discipline (race containment):
  * ``meta.json``  — written once by ``start_job`` before the supervisor
    exists, then owned exclusively by the supervisor (launching → running →
    done | failed). Everyone else only reads it. The one sanctioned
    takeover is orphan adoption: supervisor AND child both dead while the
    state still says running, re-checked after a re-read.
  * closed state enum: ``launching | running | done | failed | lost``.
    ``lost`` is orphan adoption's verdict: the supervisor vanished mid-run, so
    nothing is known about the exit — it is NOT ``done`` (no exit status) and
    NOT a timeout. It finalizes like ``done`` but carries ``LOST_NOTICE``.
  * ``kill``       — marker file, created by ``ctx job --kill`` *before*
    signalling, so any later finalizer sees the intent.
  * ``finalized.json`` / ``digest`` — written only by finalizers; the whole
    path is idempotent (content-addressed blobs and manifest), so two
    concurrent finalizers converge on byte-identical results.
"""

from __future__ import annotations

from ctx.textutil import clip_redacting  # redaction-aware clips
from ctx.selfcmd import module_argv

from ctx import bounds

import json
import os
import re
import shutil
import signal as signal_mod
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any

from ctx._proc import exit_status, wait_or_kill
from ctx.capture import CHUNK, CappedSpool, command_cap, stream_cap
from ctx.store import Store, _atomic_write
from ctx.textutil import short_id
from ctx.workspace import Workspace


class JobError(Exception):
    pass


_POLL_S = 0.04  # local-disk state poll; latency floor for inline finalize
_CLIP_COLS = 200  # spool display: clip long lines at this many chars
_MAX_STATUS_LINES = 40  # hard bound on spool lines shown in one status
_QUIET_AFTER_S = 60  # spool silence before status says so (never acted on)

# Pinned wording: an agent that cannot tell "finished" from "stopped partway"
# either trusts partial side effects or blindly reruns them. Fixed bytes so the
# answer is identical wherever it surfaces (status, digest, replay).
LOST_NOTICE = (
    "ctx stopped while this was running, so it may have partly run. "
    "Check its effects before running it again."
)
_QUIET_NOTICE = "quiet {n}s: no new output; may be hung or an idle server. Check before waiting more."
_NO_RERUN = "output incomplete: do not blindly rerun, it may have repeated side effects."
# Notices ride in every status poll; keep them a bounded handful of tokens.
assert len(_QUIET_NOTICE.format(n=99999).encode()) <= 192
assert len(_NO_RERUN.encode()) <= 192
assert len(LOST_NOTICE.encode()) <= 192
# A lost job's capped stream is rebuilt from its ring when the supervisor left
# a consistent checkpoint; when it did not, the digest says the tail is gone.
_RING_LOST_NOTICE = (
    "output incomplete: capture ring lost with the supervisor ({names}); "
    "only the stored head of {what} is kept."
)


# ------------------------------------------------------------------ layout
def jobs_root(store: Store) -> Path:
    """Jobs live under the store's audit area: operational, outside the
    repository (no pollution), never part of content identity."""
    return store.audit_dir / "jobs"


def _job_dir(store: Store, job_id: str) -> Path:
    return jobs_root(store) / job_id


def _new_job_id() -> str:
    # Operational identity, never content identity: 12 hex chars of OS
    # randomness name the job directory and the transcript handle. The
    # id never appears in the finalized manifest or the digest body —
    # content identity there is the sha256 of bytes + normalized argv.
    return os.urandom(6).hex()


def resolve_job_id(store: Store, ref: str) -> str:
    """Accept a full 12-hex id or a unique prefix (≥6 hex chars)."""
    ref = ref.strip().removeprefix("job:").lower()
    if not re.fullmatch(r"[0-9a-f]{6,12}", ref):
        raise JobError(f"invalid job id {ref!r} (12 hex chars, ≥6 for a prefix)")
    root = jobs_root(store)
    if (root / ref).is_dir() and len(ref) == 12:
        return ref
    matches = sorted(p.name for p in root.glob(ref + "*") if p.is_dir()) if root.is_dir() else []
    if not matches:
        raise JobError(f"unknown job {ref!r} in this workspace (see `ctx jobs`)")
    if len(matches) > 1:
        raise JobError(f"ambiguous job prefix {ref!r}: " + ", ".join(matches))
    return matches[0]


# -------------------------------------------------------------------- meta
def _write_meta(jobdir: Path, meta: dict[str, Any]) -> None:
    _atomic_write(jobdir / "meta.json", json.dumps(meta, sort_keys=True).encode("utf-8"))


_LAUNCHER_PID_NAME = "launcher.pid"


def _launcher_pid(jobdir: Path) -> int | None:
    """The supervisor pid the launcher recorded, or None before it did."""
    try:
        return int((jobdir / _LAUNCHER_PID_NAME).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _read_meta(jobdir: Path) -> dict[str, Any]:
    try:
        return json.loads((jobdir / "meta.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise JobError(f"unknown job {jobdir.name!r} in this workspace") from None
    except json.JSONDecodeError as e:  # pragma: no cover - atomic writes prevent this
        raise JobError(f"corrupt job metadata for {jobdir.name}: {e}") from None


def _proc_state(pid: int) -> str | None:
    """The one-letter state in ``/proc/<pid>/stat`` (Linux), else None."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read(512)
    except OSError:
        return None
    # "pid (comm) S ...": comm may hold spaces and parens, so split at the last ')'.
    tail = raw.rpartition(b")")[2].split()
    return tail[0].decode("ascii", "replace") if tail else None


def _pid_alive(pid: int | None) -> bool:
    """True while ``pid`` is a live process. A zombie (exited, not yet
    waited for) is dead: ``os.kill(pid, 0)`` succeeds for one, so a killed
    supervisor that its still-running launcher never reaped read as alive
    for as long as the launcher polled."""
    if not pid or pid < 0:
        return False
    wnohang = getattr(os, "WNOHANG", None)
    if wnohang is not None:
        try:
            # Our own child: reap it if it has exited. Anyone else's pid
            # raises ChildProcessError and falls through to the probe.
            if os.waitpid(pid, wnohang)[0] == pid:
                return False
        except ChildProcessError:
            pass
        except OSError:  # pragma: no cover - platform quirks
            pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - exists under another uid
        return _proc_state(pid) != "Z"
    return _proc_state(pid) not in ("Z", "X")


def _adopt_if_orphaned(jobdir: Path, meta: dict[str, Any]) -> dict[str, Any]:
    """If both the supervisor and the child died without a state transition
    (host crash, external SIGKILL of the whole tree), take over meta once.
    Gated on a re-read so a supervisor writing 'done' concurrently wins."""
    if meta.get("state") == "launching":
        # Never left "launching": the supervisor died before its first
        # state write. Without this, `ctx job <id> --wait` polled forever.
        sup = _launcher_pid(jobdir)
        if sup is None or _pid_alive(sup):
            return meta
        meta = _read_meta(jobdir)
        if meta.get("state") != "launching":
            return meta
        meta.update(
            state="failed",
            error="supervisor exited before the job started",
            endedAt=time.time(),
            orphaned=True,
            orphaned_reason="supervisor_gone",
        )
        _write_meta(jobdir, meta)
        return meta
    if meta.get("state") != "running":
        return meta
    if _pid_alive(meta.get("supervisorPid")) or _pid_alive(meta.get("pid")):
        return meta
    meta = _read_meta(jobdir)  # re-read: the supervisor may have just written
    if meta.get("state") != "running":
        return meta
    # Two dead pids prove the supervisor is gone, not why (host crash, OOM
    # kill, external SIGKILL look the same), so the reason stays that narrow
    # and no exit status or timeout is invented.
    meta.pop("timedOut", None)
    meta.update(
        state="lost",
        exitCode=None,
        signal=None,
        endedAt=time.time(),
        orphaned=True,
        orphaned_reason="supervisor_gone",
    )
    _write_meta(jobdir, meta)
    return meta


# ------------------------------------------------------------------- start
def start_job(
    ws: Workspace,
    store: Store,
    argv: list[str],
    *,
    cwd: str | None = None,
    shell: bool = False,
    timeout: float | None = 600.0,
    focus: str | None = None,
) -> str:
    """Launch <argv> under a detached supervisor; return the job id.

    Workspace confinement mirrors execution.run_capture: the cwd must
    resolve inside the workspace root before anything is spawned.
    """
    if not argv:
        raise JobError("empty command")
    if shell and len(argv) != 1:
        raise JobError("--shell mode takes exactly one command string")
    workdir = ws.confine(cwd or ".", must_exist=True)
    rel_cwd = ws.relativize(workdir) or "."

    job_id = _new_job_id()
    jobdir = _job_dir(store, job_id)
    jobdir.mkdir(parents=True, exist_ok=False)
    (jobdir / "stdout").touch()
    (jobdir / "stderr").touch()
    meta: dict[str, Any] = {
        "schema": "ctx.job/v1",
        "argv": list(argv),
        "shell": bool(shell),
        "cwd": rel_cwd,  # model-visible form (manifest); abs path is operational
        "cwdAbs": str(workdir),
        "timeout": timeout,
        "captureCapBytes": ws.config.store.max_capture_bytes,
        "focus": focus,
        "state": "launching",
        "createdAt": time.time(),
    }
    # Decided here, by the launcher, because the launcher is the only party
    # in this flow that already holds a workspace. If nobody is watching the
    # `job` topic when the run starts, the supervisor stays exactly as
    # dependency-free as it has always been and no extra process is spawned.
    try:
        from ctx import relay

        meta["announce"] = any(
            w.get("topic") == "job" for w in relay.active_watches(ws.root)
        )
    except Exception:
        meta["announce"] = False
    _write_meta(jobdir, meta)

    # Defensive PYTHONPATH: works for src layouts even without an install.
    import ctx as _ctx_pkg

    pkg_parent = str(Path(_ctx_pkg.__file__).resolve().parent.parent)
    env = dict(os.environ)
    env["PYTHONPATH"] = pkg_parent + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    sup_err = (jobdir / "supervisor.err").open("wb")
    try:
        sup = subprocess.Popen(
            # -P: the cwd is the user's workspace; never import `ctx` from it.
            [*module_argv("ctx"), "job", "_supervise", str(jobdir)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=sup_err,
            start_new_session=True,  # survives the foreground `ctx run` exiting
            env=env,
        )
    finally:
        sup_err.close()
    # Record the supervisor's pid so a supervisor that dies before its first
    # state write (import failure, OOM in the window) can be recognised
    # instead of waited on forever. In its OWN file: meta.json is the
    # supervisor's document, and a parent read-modify-write of it raced the
    # supervisor's "running" write however many times it re-read first
    # (Codex review, PR #33). Two writers, two files, no race.
    _atomic_write(jobdir / _LAUNCHER_PID_NAME, str(sup.pid).encode("ascii"))
    return job_id


# ------------------------------------------- capped capture, lost supervisor
# A capped stream keeps its tail in a ring file (``<stream>.tail``) and its
# counters in the supervisor's memory; only CappedSpool.finish() turns the pair
# into the stored spool, and a supervisor that dies mid-run never gets there.
# The supervisor therefore checkpoints the counters INTO the ring file, just
# past the ring (offset tail_cap, outside what CappedSpool reads), around every
# ring write: a "dirty" record before the data, a clean one after. Finalizing a
# lost job rebuilds the spool from that checkpoint with CappedSpool itself, so
# the stored blob and capture record match a finished capped job's. A missing,
# corrupt or torn checkpoint is never guessed at: the stream is finalized from
# its head and the digest names what was lost.
_RING_STATE = struct.Struct(">8sQQQBB")  # magic, ringTotal, newlines, headNewlines, last byte, dirty
_RING_CRC = struct.Struct(">I")
_RING_MAGIC = b"CTXRING1"


def _pack_ring_state(ring_total: int, newlines: int, head_nl: int, last: int, dirty: bool) -> bytes:
    body = _RING_STATE.pack(_RING_MAGIC, ring_total, newlines, head_nl, last, int(dirty))
    return body + _RING_CRC.pack(zlib.crc32(body))


class _CheckpointedSpool(CappedSpool):
    """CappedSpool that leaves a recoverable counter record in its ring file."""

    def _checkpoint(self, dirty: bool) -> None:
        state = _pack_ring_state(
            self._ring_total, self.newlines, self._head_nl,
            self._last[0] if self._last else 0, dirty,
        )
        self._ring.seek(self.tail_cap)  # flushes whatever was buffered first
        self._ring.write(state)
        self._ring.flush()

    def _ring_write(self, data: bytes) -> None:
        self._checkpoint(True)  # a kill inside the write leaves this: unusable, and says so
        super()._ring_write(data)
        self._ring.flush()
        self._checkpoint(False)


class _RingLost(Exception):
    """The ring (or its checkpoint) cannot be turned back into a spool."""


def _recover_capped_stream(
    jobdir: Path, name: str, cap_bytes: Any, scratch: Path
) -> tuple[Path, dict[str, Any] | None]:
    """Assemble ``name``'s head + ring the way ``CappedSpool.finish()`` does.

    Works on copies inside ``scratch``: the job directory is never modified,
    so concurrent finalizers converge on identical bytes. Returns the
    assembled spool path and the capture block (None when nothing was
    dropped). Raises :class:`_RingLost` when it cannot."""
    head_src = jobdir / name
    ring_src = jobdir / (name + ".tail")
    per_stream = stream_cap(command_cap(cap_bytes))
    head_cap = per_stream // 2
    tail_cap = per_stream - head_cap
    try:
        with ring_src.open("rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(tail_cap)
            raw = fh.read(_RING_STATE.size + _RING_CRC.size + 1)
        if len(raw) != _RING_STATE.size + _RING_CRC.size:
            raise _RingLost("no checkpoint")
        magic, ring_total, newlines, head_nl, last, dirty = _RING_STATE.unpack_from(raw, 0)
        (crc,) = _RING_CRC.unpack_from(raw, _RING_STATE.size)
        if crc != zlib.crc32(memoryview(raw)[: _RING_STATE.size]):
            raise _RingLost("corrupt checkpoint")
        if magic != _RING_MAGIC or dirty:
            raise _RingLost("torn or foreign checkpoint")
        if head_src.stat().st_size != head_cap or size < min(ring_total, tail_cap):
            raise _RingLost("head or ring shorter than the checkpoint says")
        spool = CappedSpool(scratch / name, per_stream)
        try:
            with head_src.open("rb") as src:
                while chunk := src.read(CHUNK):
                    spool._put(chunk)
            shutil.copyfile(ring_src, scratch / (name + ".tail"))
            spool._head = head_cap
            spool._head_nl = head_nl
            spool._ring = spool.ring_path.open("r+b")
            spool._ring_total = ring_total
            spool.total = head_cap + ring_total
            spool.newlines = newlines
            spool._last = bytes([last])
            block = spool.finish()
        except BaseException:
            spool._fh.close()
            raise
    except OSError as e:
        raise _RingLost(str(e)) from None
    return scratch / name, block


# -------------------------------------------------------------- supervisor
def supervise_main(jobdir_str: str) -> int:
    """`ctx job _supervise <jobdir>` — the hidden, detached supervisor.

    Dependency-free by design: everything it needs (argv, shell flag, abs
    cwd, timeout) is read from meta.json; it never resolves a workspace or
    opens the store. It is the sole writer of meta.json from here on.
    """
    jobdir = Path(jobdir_str)
    meta = json.loads((jobdir / "meta.json").read_text(encoding="utf-8"))
    argv = list(meta["argv"])
    shell = bool(meta["shell"])
    if shell:
        from ctx._proc import shell_popen_args

        popen_args, popen_shell = shell_popen_args(argv[0])
    else:
        popen_args, popen_shell = argv, False

    def started(proc: subprocess.Popen) -> bool:
        meta.update(
            state="running",
            pid=proc.pid,  # pgid == pid (start_new_session)
            supervisorPid=os.getpid(),
            startedAt=time.time(),
        )
        _write_meta(jobdir, meta)
        return wait_or_kill(proc, meta.get("timeout"))

    import ctx.capture as capture_mod

    try:
        # The spools are capped exactly as a foreground capture's are
        # (ctx.capture); the launcher recorded the workspace's cap in meta.
        # In this single-purpose process the spool class is swapped for one
        # that checkpoints its counters, so a supervisor that dies mid-run
        # leaves a ring finalize_job can rebuild (see _recover_capped_stream).
        plain_spool = capture_mod.CappedSpool
        capture_mod.CappedSpool = _CheckpointedSpool
        try:
            outcome = capture_mod.capture_process(
                popen_args,
                out_path=jobdir / "stdout",
                err_path=jobdir / "stderr",
                cap_bytes=command_cap(meta.get("captureCapBytes")),
                wait=started,
                cwd=meta["cwdAbs"],
                shell=popen_shell,
                stdin=subprocess.DEVNULL,
                start_new_session=True,  # own group: killable without touching us
            )
        finally:
            capture_mod.CappedSpool = plain_spool
    except FileNotFoundError:
        meta.update(state="failed", error=f"command not found: {argv[0]}")
        _write_meta(jobdir, meta)
        return 1
    except OSError as e:
        meta.update(state="failed", error=f"spawn failed: {e}")
        _write_meta(jobdir, meta)
        return 1
    proc = outcome["proc"]
    timed_out = outcome["waited"]
    capture = {k: v for k, v in outcome["capture"].items() if v}
    if capture:
        meta["capture"] = capture
    if outcome["outputLimited"]:
        meta["outputLimited"] = True

    exit_code, sig_name = exit_status(proc.returncode)
    meta.update(
        state="done",
        exitCode=exit_code,
        signal=sig_name,
        timedOut=timed_out,
        endedAt=time.time(),
    )
    _write_meta(jobdir, meta)

    # The one thing the supervisor does beyond spooling: if somebody asked to
    # be told, hand the announcement to a detached child rather than doing it
    # here. This function's contract is that it "never resolves a workspace or
    # opens the store", and finalizing a job requires both — so it shells out
    # to a fresh `ctx` instead of importing its way around the invariant.
    # Without this, a finished background job is invisible until an agent
    # remembers to poll, which is the gap the relay exists to close.
    if meta.get("announce"):
        try:
            subprocess.Popen(
                [*module_argv("ctx"), "job", jobdir.name, "--announce"],
                cwd=meta["cwdAbs"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=os.environ,
            )
        except Exception:  # noqa: BLE001 — an unannounced job is still a done job
            pass
    return 0


def announce_job(ws: Workspace, store: Store, job_id: str) -> list[dict[str, Any]]:
    """Finalize a done job and publish its address to the relay.

    The signal carries the ``run:`` address and a one-line outcome, never the
    output — the receiving agent resolves it under its own permissions and
    pays only for what it reads. Returns the queued signals (empty when
    nobody is watching, which is not an error).
    """
    from ctx import relay

    digest, manifest = finalize_job(ws, store, job_id)
    meta = _read_meta(_job_dir(store, job_id))
    result = manifest.get("result") or {}
    code = result.get("exitCode")
    outcome = (
        "lost, may have partly run"
        if meta.get("state") == "lost" and not result.get("timedOut")
        else "timed out"
        if result.get("timedOut")
        else f"signal {result['signal']}"
        if result.get("signal")
        else f"exit {code}"
    )
    argv = clip_redacting(" ".join(str(a) for a in (meta.get("argv") or [])), 80)
    short = short_id(manifest["id"])
    return relay.publish(
        ws.root,
        topic="job",
        selector=job_id,
        ref=f"run:{short}#stdout",
        origin="ctx-job",
        note=f"{argv} — {outcome}",
    )


# ---------------------------------------------------------------- finalize
def finalize_job(ws: Workspace, store: Store, job_id: str) -> tuple[str, dict[str, Any]]:
    """Turn a done job's spools into a real run manifest + digest.

    Idempotent: a previously finalized job returns the stored digest and
    manifest. The manifest is synthesized in exactly the shape
    execution.run_capture produces, so the digest path (and therefore
    search/get/diff over run:<id>) behaves identically to a foreground
    capture — and identical bytes + argv yield an identical manifest id.
    """
    jobdir = _job_dir(store, job_id)
    fin_path = jobdir / "finalized.json"
    if fin_path.is_file():
        info = json.loads(fin_path.read_text(encoding="utf-8"))
        digest = (jobdir / "digest").read_text(encoding="utf-8")
        return digest, store.get_manifest(info["manifestId"])

    meta = _read_meta(jobdir)
    if meta.get("state") == "failed":
        raise JobError(f"job {job_id} failed to launch: {meta.get('error', 'unknown')}")
    if meta.get("state") not in ("done", "lost"):
        raise JobError(f"job {job_id} is still {meta.get('state', 'unknown')}; not finalizable")

    from ctx.digest import render_run_digest
    from ctx.execution import invocation_manifest, stream_entries

    for name in ("stdout", "stderr"):
        if not (jobdir / name).exists():  # pragma: no cover - created at start
            (jobdir / name).touch()
    paths = {n: jobdir / n for n in ("stdout", "stderr")}
    capture = dict(meta.get("capture") or {})
    incomplete: list[str] = []
    scratch: Path | None = None
    try:
        if meta.get("state") == "lost":
            # The supervisor died before CappedSpool.finish() could fold a
            # capped stream's ring into its spool: do that here.
            for n in paths:
                if not (jobdir / (n + ".tail")).exists():
                    continue
                scratch = scratch or Path(tempfile.mkdtemp(prefix=".recover-", dir=jobdir))
                try:
                    paths[n], block = _recover_capped_stream(
                        jobdir, n, meta.get("captureCapBytes"), scratch
                    )
                except _RingLost:
                    incomplete.append(n)
                else:
                    if block:
                        capture[n] = block
        streams = stream_entries(store, paths, capture=capture or None)
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)

    exit_code = meta.get("exitCode")
    sig_name = meta.get("signal")
    timed_out = bool(meta.get("timedOut"))
    # A --kill lands as a timedOut-style result — but only when the SIGKILL
    # actually took the process (kill racing a clean exit honors the real
    # exit status rather than fabricating a timeout).
    killed = (jobdir / "kill").exists()
    if killed and sig_name == "SIGKILL":
        timed_out = True
    # A lost job has no exit status to honor. A kill that raced orphan
    # adoption still reads as the timeout-style result it always did; only an
    # unrequested loss gets the "may have partly run" answer.
    lost = meta.get("state") == "lost"
    if lost:
        exit_code, sig_name, timed_out = None, None, killed
    lost_notice = lost and not killed

    # The shared shape (R7). This used to be a hand-kept copy of
    # run_capture's literal, with a comment promising it stayed "exactly the
    # shape run_capture produces"; the promise is now structural, which is
    # what makes identical bytes + argv yield an identical manifest id
    # whether the command ran in the foreground or under a supervisor.
    manifest = invocation_manifest(
        ws,
        cwd=meta["cwd"],
        argv=list(meta["argv"]),
        shell=bool(meta["shell"]),
        exit_code=exit_code,
        signal=sig_name,
        timed_out=timed_out,
        streams=streams,
    )
    if meta.get("outputLimited"):
        manifest["result"]["outputLimited"] = True
    if incomplete:
        # Additive and absent otherwise: ids of every other run are unchanged.
        manifest["result"]["outputIncomplete"] = incomplete
    mid = store.put_manifest(manifest, kind="run")
    manifest["id"] = f"sha256:{mid}"
    digest, final_manifest = render_run_digest(store, ws, manifest, focus=meta.get("focus"))
    notices = [LOST_NOTICE] if lost_notice else []
    if incomplete:
        notices.append(_RING_LOST_NOTICE.format(
            names=", ".join(incomplete),
            what="it" if len(incomplete) == 1 else "each",
        ))
    if notices:
        # Added after the manifest is stored: the digest has no notice slot,
        # and the manifest id must stay a function of bytes + argv alone.
        digest = "\n".join([*notices, digest])

    _atomic_write(jobdir / "digest", digest.encode("utf-8"))
    _atomic_write(
        fin_path,
        json.dumps(
            {"manifestId": final_manifest["id"].removeprefix("sha256:")}, sort_keys=True
        ).encode("utf-8"),
    )
    return digest, final_manifest


# -------------------------------------------------------------- wait / kill
def wait_for_done(store: Store, job_id: str, *, timeout: float | None = None) -> bool:
    """Poll until the job leaves running states. True = finalizable/finalized,
    raises JobError on a failed launch, False = still running at timeout."""
    jobdir = _job_dir(store, job_id)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        if (jobdir / "finalized.json").is_file():
            return True
        meta = _read_meta(jobdir)
        if meta.get("state") in ("running", "launching"):
            meta = _adopt_if_orphaned(jobdir, meta)
        if meta.get("state") in ("done", "lost"):
            return True
        if meta.get("state") == "failed":
            raise JobError(f"job {job_id} failed to launch: {meta.get('error', 'unknown')}")
        if deadline is not None and time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_S)


def kill_job(ws: Workspace, store: Store, job_id: str, *, settle_s: float = 8.0) -> tuple[str, dict[str, Any]]:
    """SIGKILL the job's process group and finalize what spooled."""
    jobdir = _job_dir(store, job_id)
    if (jobdir / "finalized.json").is_file():
        return finalize_job(ws, store, job_id)
    # Marker before signal: any finalizer that runs later sees the intent.
    # Not for a job already in a terminal state: a kill that lands before
    # orphan adoption still reads as a timeout, but one that arrives after the
    # loss was recorded must not rewrite the loss as one.
    if _read_meta(jobdir).get("state") not in ("done", "lost", "failed"):
        _atomic_write(jobdir / "kill", b"")
    deadline = time.monotonic() + settle_s
    # The pid appears only once the supervisor reaches "running".
    while True:
        meta = _read_meta(jobdir)
        state = meta.get("state")
        if state in ("done", "failed", "lost") or meta.get("pid"):
            break
        if time.monotonic() >= deadline:
            raise JobError(f"job {job_id} never started; nothing to kill")
        time.sleep(_POLL_S)
    if state == "running":
        try:
            os.killpg(int(meta["pid"]), signal_mod.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # already gone (or unsignalable): the supervisor settles state
        # Let the supervisor record the death; adopt only if it died too.
        settle_deadline = time.monotonic() + settle_s  # separate deadline: don't share the wait-for-pid budget
        while time.monotonic() < settle_deadline:
            meta = _read_meta(jobdir)
            if meta.get("state") != "running":
                break
            meta = _adopt_if_orphaned(jobdir, meta)
            if meta.get("state") != "running":
                break
            time.sleep(_POLL_S)
        if meta.get("state") == "running":
            raise JobError(f"job {job_id}: kill signalled but state did not settle")
    return finalize_job(ws, store, job_id)


# ------------------------------------------------------------------ status
def _clip(line: str) -> str:
    return line if len(line) <= _CLIP_COLS else clip_redacting(line, _CLIP_COLS - 1) + "…"


def _tail_of(lines: list[str], tail: int) -> list[str]:
    """The last ``tail`` lines -- and NO lines when ``tail`` is 0.

    `lines[-tail:]` is `lines[0:]` at zero, so `ctx job <id> --tail 0`, an
    explicit request for no live tail, dumped the entire spool. Negative
    indexing turning a request for nothing into a request for everything is
    the same shape ctx.bounds exists for; it just was not spelled `max(1, n)`,
    which is all the adoption test was looking for.
    """
    n = bounds.count(tail)
    return lines[len(lines) - n :] if n else []


def _spool_excerpt(path: Path, head: int, tail: int) -> list[str]:
    """Bounded head/tail of a (possibly still-growing) spool file. Reads at
    most 64 KiB from each end; never returns more than head+tail+1 lines."""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size == 0:
        return []
    window = 64 * 1024
    with path.open("rb") as fh:
        head_text = fh.read(window).decode("utf-8", "replace")
        if size <= window:
            lines = head_text.splitlines()
            if len(lines) <= head + tail:
                return [_clip(ln) for ln in lines]
            omitted = len(lines) - head - tail
            return (
                [_clip(ln) for ln in lines[:head]]
                + [f"... ({omitted} lines omitted) ..."]
                + [_clip(ln) for ln in _tail_of(lines, tail)]
            )
        fh.seek(size - window)
        tail_text = fh.read(window).decode("utf-8", "replace")
    head_lines = head_text.splitlines()[:head]
    tail_lines = tail_text.splitlines()[1:]  # first tail line is likely partial
    return (
        [_clip(ln) for ln in head_lines]
        + ["... (middle omitted; spool exceeds preview window) ..."]
        + [_clip(ln) for ln in _tail_of(tail_lines, tail)]
    )


def _spool_lines_so_far(path: Path) -> int:
    from ctx.execution import _count_lines

    try:
        return _count_lines(path)
    except OSError:
        return 0


def _runtime_s(meta: dict[str, Any], now: float | None = None) -> int:
    """Terminal states measure to endedAt, so a finished job's status is
    stable; only a live job reads the clock (``now`` makes that explicit)."""
    now = time.time() if now is None else now
    start = meta.get("startedAt") or meta.get("createdAt") or now
    end = meta.get("endedAt") or now
    return max(0, int(end - start))


def _quiet_s(jobdir: Path, meta: dict[str, Any], now: float) -> int | None:
    """Whole seconds since the spool last grew, for a live job; else None.

    Only file mtimes and the caller's ``now``: no /proc, no CPU sampling, so
    the answer is the same on every platform and fully reproducible."""
    if meta.get("state") not in ("running", "launching"):
        return None
    newest: float | None = None
    for name in ("stdout", "stderr", "stdout.tail", "stderr.tail"):
        try:
            m = (jobdir / name).stat().st_mtime
        except OSError:
            continue
        newest = m if newest is None else max(newest, m)
    if newest is None:
        newest = meta.get("startedAt") or meta.get("createdAt")
    if newest is None:
        return None
    return max(0, int(now - newest))


def _command_display(meta: dict[str, Any]) -> str:
    cmd = meta["argv"][0] if meta.get("shell") else " ".join(meta["argv"])
    return cmd if len(cmd) <= 120 else clip_redacting(cmd, 119) + "…"


def backgrounded_status(store: Store, job_id: str) -> str:
    """The bounded handoff `ctx run --bg` prints when the patience window
    expires. Runtime is coarse whole seconds — operational, never identity."""
    jobdir = _job_dir(store, job_id)
    meta = _read_meta(jobdir)
    n = _spool_lines_so_far(jobdir / "stdout")
    return "\n".join(
        [
            f"[ctx job:{job_id} backgrounded · running {_runtime_s(meta)}s · "
            f"stdout {n} lines so far]",
            "next:",
            f"  ctx job {job_id}            # bounded status + live tail",
            f"  ctx job {job_id} --tail 40  # more of the live tail",
            f"  ctx job {job_id} --wait     # block until done, then digest",
        ]
    )


def job_status(store: Store, job_id: str, *, tail: int | None = None, now: float | None = None) -> str:
    """`ctx job <id>` on a non-finalized job: bounded live view of the spool.
    Never more than ~40 spool lines; long lines clipped. A pure function of
    meta + spool + ``now`` (default: the clock), so two calls with the same
    inputs are byte-identical."""
    now = time.time() if now is None else now
    jobdir = _job_dir(store, job_id)
    meta = _read_meta(jobdir)
    if meta.get("state") in ("running", "launching"):
        meta = _adopt_if_orphaned(jobdir, meta)
    state = meta.get("state", "unknown")
    if state == "failed":
        return f"[ctx job:{job_id} failed]\nerror: {meta.get('error', 'unknown')}"

    out_n = _spool_lines_so_far(jobdir / "stdout")
    err_n = _spool_lines_so_far(jobdir / "stderr")
    lines = [
        f"[ctx job:{job_id} {state} · runtime {_runtime_s(meta, now)}s · "
        f"stdout {out_n} lines so far · stderr {err_n} lines]",
        f"command: {_command_display(meta)}",
    ]
    if state == "lost":
        lines.append(LOST_NOTICE)
    quiet = _quiet_s(jobdir, meta, now)
    if quiet is not None and quiet >= _QUIET_AFTER_S:
        lines.append(_QUIET_NOTICE.format(n=quiet))
    if tail is not None:
        tail = min(bounds.count(tail), _MAX_STATUS_LINES)
        head_n, tail_n = 0, tail
    else:
        head_n, tail_n = 6, 18
    over = [n for n in ("stdout", "stderr") if (jobdir / f"{n}.tail").exists()]
    if over:
        # Past the head the spool stops growing (ctx.capture): the counts
        # and the "live tail" above describe the stored head only.
        lines.append(f"capture: capped ({', '.join(over)}): the counts and excerpt cover "
                     "the stored head; the rest is kept as a bounded tail and the "
                     "middle is dropped (exact counts in the final digest). " + _NO_RERUN)
    excerpt = _spool_excerpt(jobdir / "stdout", head_n, tail_n)
    if excerpt:
        lines.append("stdout (live tail):")
        lines.extend("  " + ln for ln in excerpt)
    if err_n:
        lines.append("stderr (live tail):")
        lines.extend("  " + ln for ln in _spool_excerpt(jobdir / "stderr", 0, 6))
    lines += [
        "next:",
        f"  ctx job {job_id} --wait     # block until done, then digest",
        f"  ctx job {job_id} --tail 40  # more of the live tail",
        f"  ctx job {job_id} --kill     # SIGKILL the group; finalize what spooled",
    ]
    return "\n".join(lines)


def job_state(store: Store, job_id: str) -> str:
    """Coarse lifecycle state: launching | running | done | failed | lost | finalized."""
    jobdir = _job_dir(store, job_id)
    if (jobdir / "finalized.json").is_file():
        return "finalized"
    meta = _read_meta(jobdir)
    if meta.get("state") in ("running", "launching"):
        meta = _adopt_if_orphaned(jobdir, meta)
    return str(meta.get("state", "unknown"))


def list_jobs(store: Store) -> str:
    """`ctx jobs`: one bounded line per job. Ages are coarse whole seconds
    (operational output); digests themselves stay free of any of this."""
    root = jobs_root(store)
    entries: list[tuple[float, str, str]] = []
    for jobdir in sorted(root.iterdir()) if root.is_dir() else []:
        if not jobdir.is_dir():
            continue
        try:
            meta = _read_meta(jobdir)
        except JobError:
            continue
        jid = jobdir.name
        fin = jobdir / "finalized.json"
        if fin.is_file():
            try:
                short = short_id(json.loads(fin.read_text(encoding="utf-8"))["manifestId"])
            except (OSError, json.JSONDecodeError, KeyError):  # pragma: no cover
                short = "?"
            desc = f"finalized → run:{short}"
        else:
            if meta.get("state") in ("running", "launching"):
                meta = _adopt_if_orphaned(jobdir, meta)
            state = meta.get("state", "unknown")
            desc = state
            if state in ("running", "done", "lost"):
                desc += f" · runtime {_runtime_s(meta)}s"
            if state == "failed":
                desc += f" · {meta.get('error', 'unknown')}"
        entries.append(
            (float(meta.get("createdAt", 0.0)), jid, f"job:{jid}  {desc}  · {_command_display(meta)}")
        )
    if not entries:
        return "no jobs for this workspace"
    entries.sort()
    return "\n".join([f"[ctx jobs · {len(entries)}]"] + ["  " + e[2] for e in entries])
