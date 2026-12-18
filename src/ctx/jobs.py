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
    concurrent finalizers converge on byte-identical results. ``ctx run
    --bg-after T --passthrough`` that printed a job's output inline records
    what it printed and its run address the same way (:func:`record_delivered`).
  * ``backgrounded`` — marker, written by the launcher once ``ctx run`` has
    handed back a job handle (at once for ``--bg``, when the window expires
    for ``--bg-after``). Only such a job is announced to the relay: one whose
    result ``ctx run`` already printed inline is never announced again.
  * ``announced`` — created exclusively by the one announcer that publishes.
  * ``waitstate.json`` — written only by waiters (``ctx job <id> --wait``),
    atomically, at the end of each wait: per stream, the byte offset and
    line count the wait had reported, so the next wait's wake rules see only
    output that is new to it (:func:`wait_job`). Never read by a finalizer:
    nothing about a wait enters a manifest or a digest.
"""

from __future__ import annotations

from ctx.textutil import clip_redacting  # redaction-aware clips
from ctx.selfcmd import module_argv

from ctx import bounds

import contextlib
import contextvars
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

from ctx._proc import exit_status, wait_or_kill
from ctx.cachettl import WAIT_SLICE_S
from ctx.capture import CHUNK, CappedSpool, command_cap, stream_cap
from ctx.store import Store, _atomic_write
from ctx.textutil import (
    EVIDENCE_LINE_CHARS,
    PEM_LOOKBEHIND_CHARS,
    REDACTION_CONTEXT_CHARS,
    TOKEN_RUN_SCAN_CHARS,
    short_id,
)
from ctx.workspace import Workspace


class JobError(Exception):
    pass


class JobLaunchError(JobError):
    """The job never started. ``kind`` is ``not_found`` when its program
    does not exist (``ctx run`` exits 127 for that, as in the foreground),
    else ``spawn``."""

    def __init__(self, message: str, kind: str = "spawn"):
        super().__init__(message)
        self.kind = kind
        self.detail = message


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


@contextlib.contextmanager
def _job_lock(jobdir: Path) -> Iterator[None]:
    """An exclusive advisory lock on the job directory, for the writes that
    read first (finalization, the decider's interval). Held only for the
    critical section; the kernel drops it if the holder dies. Without
    ``fcntl`` (not POSIX), no lock: the old, racy behaviour."""
    try:
        import fcntl
    except ImportError:  # pragma: no cover - not POSIX
        yield
        return
    fd = os.open(jobdir, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing releases the lock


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
    backgrounded: bool = False,
) -> str:
    """Launch <argv> under a detached supervisor; return the job id.

    Workspace confinement mirrors execution.run_capture: the cwd must
    resolve inside the workspace root before anything is spawned, and the
    command gets the environment run_capture gives it (the caller's, with
    the same git ceiling; never ctx's own ``PYTHONPATH``, which only the
    supervisor needs). ``backgrounded`` (``ctx run --bg``) writes the
    ``backgrounded`` marker before the supervisor exists.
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
        # Who prints the result if the job ends inside a --bg-after window:
        # a job whose launcher is gone without doing so is announced
        # (_undelivered). The resident daemon runs `ctx run` for ctx-client,
        # which is then the launcher (launched_for).
        "launcherPid": _LAUNCHER_PID.get() or os.getpid(),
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
    if backgrounded:
        mark_backgrounded(jobdir)

    # Defensive PYTHONPATH for the SUPERVISOR: works for src layouts even
    # without an install. The command must not inherit it (it put ctx's own
    # packages ahead of the project's for every pytest, pip or tox a job ran)
    # nor miss run_capture's git ceiling, so the supervisor is handed the
    # difference between its environment and the command's and undoes it
    # (_child_env). Paths and flags only: nothing secret, and never on disk.
    from ctx.execution import _isolated_child_env

    import ctx as _ctx_pkg

    child_env = _isolated_child_env(ws, workdir, None)
    pkg_parent = str(Path(_ctx_pkg.__file__).resolve().parent.parent)
    env = dict(os.environ)
    env["PYTHONPATH"] = pkg_parent + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    delta = {k: child_env.get(k) for k in set(env) | set(child_env)
             if env.get(k) != child_env.get(k)}
    env[CHILD_ENV_VAR] = json.dumps(delta, sort_keys=True)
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
    child_env = _child_env(os.environ)  # also drops the hand-over variable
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
                env=child_env,
            )
        finally:
            capture_mod.CappedSpool = plain_spool
    except FileNotFoundError:
        meta.update(state="failed", error=f"command not found: {argv[0]}", errorKind="not_found")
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
    # remembers to poll, which is the gap the relay exists to close. Not a
    # job whose output `ctx run --bg-after` printed inline: that was
    # delivered already (the launcher covers the race, see
    # launcher_backgrounded).
    if meta.get("announce") and _undelivered(jobdir, meta):
        _spawn_announcer(jobdir, meta)
    return 0


def _undelivered(jobdir: Path, meta: dict[str, Any]) -> bool:
    """Must the relay be told about this ended job? Yes when ``ctx run``
    handed it back as a handle (``backgrounded``), and when the ``ctx run
    --bg-after`` that started it is gone without printing its result (its
    host stopped the call inside the window): nothing then printed the
    job's handle, so the relay is the only place it surfaces. No while that
    launcher is alive (it prints the result inline, or marks the job
    backgrounded and covers the race itself), and never once it marked the
    job ``delivered``."""
    if (jobdir / DELIVERED_NAME).exists():
        return False
    if (jobdir / BACKGROUNDED_NAME).exists():
        return True
    launcher = meta.get("launcherPid")
    if not isinstance(launcher, int) or isinstance(launcher, bool) or _pid_alive(launcher):
        return False
    return not (jobdir / DELIVERED_NAME).exists()  # marked just before it went


#: The variable that hands the supervisor the difference between its own
#: environment and the command's (JSON ``{name: value or null}``).
CHILD_ENV_VAR = "CTX_JOB_CHILD_ENV"
BACKGROUNDED_NAME = "backgrounded"
DELIVERED_NAME = "delivered"
ANNOUNCED_NAME = "announced"


def _child_env(environ: Any) -> dict[str, str]:
    """The command's environment: the supervisor's, with the launcher's
    hand-over (:data:`CHILD_ENV_VAR`) applied and removed. ``environ`` (the
    live ``os.environ``) loses the hand-over variable too, so nothing the
    supervisor starts later sees it."""
    raw = environ.pop(CHILD_ENV_VAR, None)
    env = dict(environ)
    try:
        delta = json.loads(raw) if raw else {}
    except ValueError:
        delta = {}
    if isinstance(delta, dict):
        for k, v in delta.items():
            if not isinstance(k, str):
                continue
            if v is None:
                env.pop(k, None)
            elif isinstance(v, str):
                env[k] = v
    return env


def _spawn_announcer(jobdir: Path, meta: dict[str, Any]) -> None:
    """Start the detached ``ctx job <id> --announce`` (it publishes at most
    once per job: :func:`announce_job`)."""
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
    except (OSError, ValueError, KeyError):  # an unannounced job is still a done job
        pass


def mark_backgrounded(jobdir: Path) -> None:
    """Record that ``ctx run`` handed this job back as a handle."""
    _atomic_write(jobdir / BACKGROUNDED_NAME, b"")


#: The process a ``ctx run`` in this context prints to, when that is not
#: this one: the resident daemon runs ``ctx run`` for ``ctx-client``.
_LAUNCHER_PID: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "ctx_job_launcher_pid", default=None)


@contextlib.contextmanager
def launched_for(pid: int | None) -> Iterator[None]:
    """Jobs started in this block record ``pid`` (the client the daemon runs
    ``ctx run`` for) as their launcher: the process the result is printed
    to, whose death inside a ``--bg-after`` window gets the job announced.
    None (the client's pid is unknown) keeps this process."""
    token = _LAUNCHER_PID.set(pid if isinstance(pid, int) and not isinstance(pid, bool)
                              and pid > 0 else None)
    try:
        yield
    finally:
        _LAUNCHER_PID.reset(token)


def mark_delivered(store: Store, job_id: str) -> bool:
    """``ctx run --bg-after T``: the job ended inside the window and its
    result is about to be printed inline, so it is never announced. Not
    when the launcher it is printed to is another process that is gone (a
    ``ctx-client`` the daemon runs ``ctx run`` for, stopped inside the
    window): nothing is marked, and the job is announced from here too, as
    its supervisor may have looked while that launcher was still alive.
    Returns whether it was marked."""
    jobdir = _job_dir(store, job_id)
    try:
        meta = _read_meta(jobdir)
    except JobError:
        meta = {}
    launcher = meta.get("launcherPid")
    if (isinstance(launcher, int) and not isinstance(launcher, bool)
            and launcher != os.getpid() and not _pid_alive(launcher)):
        if (meta.get("announce") and meta.get("state") in ("done", "lost")
                and not (jobdir / ANNOUNCED_NAME).exists()):
            _spawn_announcer(jobdir, meta)
        return False
    _atomic_write(jobdir / DELIVERED_NAME, b"")
    return True


def launcher_backgrounded(store: Store, job_id: str) -> None:
    """``ctx run --bg-after T``: the window expired, a handle is printed.

    Marks the job, then covers the race with its supervisor: a job that
    ended between the last look and the mark may have been checked for the
    marker before it existed, so it is announced from here (the announcer
    publishes once however many start)."""
    jobdir = _job_dir(store, job_id)
    mark_backgrounded(jobdir)
    try:
        meta = _read_meta(jobdir)
    except JobError:
        return
    if meta.get("announce") and meta.get("state") in ("done", "lost"):
        if not (jobdir / ANNOUNCED_NAME).exists():
            _spawn_announcer(jobdir, meta)


def record_delivered(store: Store, job_id: str, text: str, manifest: dict[str, Any]) -> None:
    """``ctx run --bg-after T --passthrough`` printed this job's result
    inline (``text``, under ``manifest``'s run address): record it as the
    job's finalization, so ``ctx jobs`` lists it with that address and
    ``ctx job <id>`` shows what was printed, not a second, different
    digest. A job another finalizer got to first keeps that record."""
    jobdir = _job_dir(store, job_id)
    fin_path = jobdir / "finalized.json"
    with _job_lock(jobdir):  # the digest and finalized.json name one run
        if fin_path.is_file():
            return
        _atomic_write(jobdir / "digest", text.encode("utf-8", "replace"))
        _atomic_write(
            fin_path,
            json.dumps({"manifestId": str(manifest["id"]).removeprefix("sha256:")},
                       sort_keys=True).encode("utf-8"),
        )


def announce_job(ws: Workspace, store: Store, job_id: str) -> list[dict[str, Any]] | None:
    """Finalize a done job and publish its address to the relay.

    The signal carries the ``run:`` address and a one-line outcome, never the
    output — the receiving agent resolves it under its own permissions and
    pays only for what it reads. Returns the queued signals (empty when
    nobody is watching, which is not an error), or None when another
    announcer already published it.
    """
    from ctx import relay

    digest, manifest = finalize_job(ws, store, job_id)
    jobdir = _job_dir(store, job_id)
    meta = _read_meta(jobdir)
    try:
        # Exactly one announcer publishes, however many were started (the
        # supervisor's, and the launcher's when the two raced).
        os.close(os.open(jobdir / ANNOUNCED_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        return None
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
        return _finalized(store, jobdir)
    with _job_lock(jobdir):
        # Under the lock, so the digest and finalized.json always name the
        # same run: two finalizers no longer render the same bytes (one may
        # be record_delivered, which records what it printed).
        if fin_path.is_file():
            return _finalized(store, jobdir)
        return _finalize_locked(ws, store, job_id, jobdir)


def _finalized(store: Store, jobdir: Path) -> tuple[str, dict[str, Any]]:
    info = json.loads((jobdir / "finalized.json").read_text(encoding="utf-8"))
    digest = (jobdir / "digest").read_text(encoding="utf-8")
    return digest, store.get_manifest(info["manifestId"])


def _finalize_locked(ws: Workspace, store: Store, job_id: str,
                     jobdir: Path) -> tuple[str, dict[str, Any]]:
    fin_path = jobdir / "finalized.json"
    meta = _read_meta(jobdir)
    if meta.get("state") == "failed":
        raise _launch_error(job_id, meta)
    if meta.get("state") not in ("done", "lost"):
        raise JobError(f"job {job_id} is still {meta.get('state', 'unknown')}; not finalizable")

    from ctx.digest import render_run_digest

    manifest, notices = _job_capture(ws, store, jobdir, meta)
    digest, final_manifest = render_run_digest(store, ws, manifest, focus=meta.get("focus"))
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


def job_capture_manifest(ws: Workspace, store: Store, job_id: str) -> dict[str, Any] | None:
    """The stored run manifest of a job that ended cleanly, before any digest
    is rendered: exactly what ``execution.run_capture`` returns for the same
    command in the foreground (identical bytes + argv ⇒ identical id).

    ``ctx run --bg-after T --passthrough`` hands it to the foreground
    emission path, so a job that ends inside the window prints what a
    foreground ``ctx run --passthrough`` prints. None when the job is not a
    clean ``done`` (still running, failed, or lost, or its capture is
    incomplete): those carry notices only :func:`finalize_job` renders."""
    jobdir = _job_dir(store, job_id)
    meta = _read_meta(jobdir)
    if meta.get("state") != "done":
        return None
    manifest, notices = _job_capture(ws, store, jobdir, meta)
    return None if notices else manifest


def _job_capture(
    ws: Workspace, store: Store, jobdir: Path, meta: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Store a done or lost job's streams and its run manifest (no digest
    yet); return the manifest and the notices its digest must carry."""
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
    notices = [LOST_NOTICE] if lost_notice else []
    if incomplete:
        notices.append(_RING_LOST_NOTICE.format(
            names=", ".join(incomplete),
            what="it" if len(incomplete) == 1 else "each",
        ))
    return manifest, notices


# -------------------------------------------------------------- wait / kill
def wait_for_done(store: Store, job_id: str, *, timeout: float | None = None) -> bool:
    """Poll until the job leaves running states. True = finalizable/finalized,
    raises JobError on a failed launch, False = still running at timeout."""
    jobdir = _job_dir(store, job_id)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        if _ended(jobdir, job_id):
            return True
        if deadline is not None and time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_S)


def _ended(jobdir: Path, job_id: str) -> bool:
    """True once the job is finalizable or finalized; raises JobError on a
    failed launch. Adopts an orphan, as every reader of a live job does."""
    if (jobdir / "finalized.json").is_file():
        return True
    meta = _read_meta(jobdir)
    if meta.get("state") in ("running", "launching"):
        meta = _adopt_if_orphaned(jobdir, meta)
    if meta.get("state") in ("done", "lost"):
        return True
    if meta.get("state") == "failed":
        raise _launch_error(job_id, meta)
    return False


def _launch_error(job_id: str, meta: dict[str, Any]) -> JobLaunchError:
    error = str(meta.get("error", "unknown"))
    kind = "not_found" if meta.get("errorKind") == "not_found" else "spawn"
    exc = JobLaunchError(f"job {job_id} failed to launch: {error}", kind)
    exc.detail = error
    return exc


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


_T = TypeVar("_T")


def _tail_of(lines: list[_T], tail: int) -> list[_T]:
    """The last ``tail`` lines -- and NO lines when ``tail`` is 0.

    `lines[-tail:]` is `lines[0:]` at zero, so `ctx job <id> --tail 0`, an
    explicit request for no live tail, dumped the entire spool. Negative
    indexing turning a request for nothing into a request for everything is
    the same shape ctx.bounds exists for; it just was not spelled `max(1, n)`,
    which is all the adoption test was looking for. And ALL of them when
    there are fewer than ``tail``: ``len(lines) - n`` is then negative and
    counts back from the end, so 11 lines with a tail of 12 gave the last one.
    """
    n = bounds.count(tail)
    return lines[max(0, len(lines) - n) :] if n else []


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


def _wait_hint(wait_slice_s: int) -> str:
    """What one ``ctx job <id> --wait`` does, for a ``next:`` line."""
    bound = f", at most {wait_slice_s}s per call" if wait_slice_s > 0 else ""
    return f"returns when done or needing attention{bound}"


def backgrounded_status(store: Store, job_id: str, *, wait_slice_s: int = WAIT_SLICE_S) -> str:
    """The bounded handoff `ctx run --bg` prints when the patience window
    expires. Runtime is coarse whole seconds — operational, never identity.
    ``wait_slice_s`` is ``[jobs] wait_slice_s``, named in the ``--wait`` line."""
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
            f"  ctx job {job_id} --wait     # {_wait_hint(wait_slice_s)}",
        ]
    )


def job_status(
    store: Store, job_id: str, *, tail: int | None = None, now: float | None = None,
    wait_slice_s: int = WAIT_SLICE_S,
) -> str:
    """`ctx job <id>` on a non-finalized job: bounded live view of the spool.
    Never more than ~40 spool lines; long lines clipped. A pure function of
    meta + spool + ``now`` (default: the clock), so two calls with the same
    inputs are byte-identical. ``wait_slice_s`` is ``[jobs] wait_slice_s``."""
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
        f"  ctx job {job_id} --wait     # {_wait_hint(wait_slice_s)}",
        f"  ctx job {job_id} --tail 40  # more of the live tail",
        f"  ctx job {job_id} --kill     # SIGKILL the group; finalize what spooled",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------- cache-aware wait
# `ctx job <id> --wait` returns at the FIRST of: the job ended (the caller
# finalizes and prints the digest); an early wake on output that is new to
# this wait (a prompt, a ready line, a --match, a --stall, the decider); the
# bound (--timeout, else [jobs] wait_slice_s, 240 s: a minute under the
# shortest prompt-cache lifetime, so the agent's next request still reads its
# cached prefix). Rules see only output NEW since the previous wait on this
# job: waitstate.json records where that wait stopped reading.
WAITSTATE_NAME = "waitstate.json"
WAITSTATE_SCHEMA = "ctx.job-wait/v1"
_STREAMS = ("stdout", "stderr")
_SCAN_EVERY_S = 0.5  # new bytes are read at most this often
_SCAN_MAX_BYTES = 256 * 1024  # and at most this many per stream per scan
_INPUT_QUIET_S = 2  # a prompt-looking last line wakes once output is this quiet
_PARTIAL_MAX_BYTES = 4096  # a longer unterminated line is not a prompt
_MATCH_LINE_CHARS = 8192  # rules look at most this much of one line
_BOUND_LINES = 3  # new lines shown when the bound is reached
_WAKE_LINES = 12  # new lines shown on an early wake
_STATUS_WINDOW = 64 * 1024  # bytes read from the end of the new output to show
#: Bytes read BEFORE the new output, for redaction only (never shown or sent):
#: a private key whose BEGIN line, or a long token whose start, an earlier
#: wait already reported is still recognised and masked in the new part.
#: The reach of ctx.textutil.secret_hits (its token-run scan plus the pattern
#: context, which also covers the 16 KiB PEM lookbehind); the decider's
#: ctx.decider.CONTEXT_CHARS is the same number (tests/test_job_wait.py).
_REDACTION_LOOKBEHIND = max(TOKEN_RUN_SCAN_CHARS, PEM_LOOKBEHIND_CHARS) + REDACTION_CONTEXT_CHARS

# Conservative on purpose: a ready line is a positive statement, and a line
# that also negates or reports a failure is never one.
_READY_RE = re.compile(
    r"\blistening\s+(?:on|at)\b"
    r"|\bserver\s+(?:is\s+)?(?:running|started|listening)\b"
    r"|\bready\s+in\s+\d+(?:\.\d+)?\s*(?:ms|s)\b"
    r"|\bcompiled\s+successfully\b"
    r"|\bwatching\s+for\s+(?:file\s+)?changes\b"
    r"|\bpress\s+ctrl\s*\+\s*c\s+to\s+(?:quit|stop)\b",
    re.IGNORECASE,
)
_NOT_READY_RE = re.compile(
    r"\b(?:not|no\s+longer|stopped|failed|failure|fail|errors?|cannot|can't|unable)\b",
    re.IGNORECASE,
)
_PROMPT_RE = re.compile(
    r"[\[(]\s*y(?:es)?\s*/\s*n(?:o)?\s*[\])]"  # [y/N] (y/n) [yes/no]
    r"|\bpass(?:word|phrase)\b[^:\n]{0,40}:"
    r"|\bpassphrase\b"
    r"|\bcontinue\s*\?"
    r"|\bpress\s+(?:enter|return)\b"
    r"|\bany\s+key\b"
    r"|\?[ \t]+$",
    re.IGNORECASE,
)


def looks_ready(line: str) -> bool:
    """A server- or watcher-ready line (``listening on``, ``server started``,
    ``ready in 312 ms``, ``compiled successfully``, ``watching for changes``,
    ``press ctrl+c to quit``), case-insensitive. A line that also says not,
    failed, error, cannot or unable is never one."""
    return bool(_READY_RE.search(line, 0, _MATCH_LINE_CHARS)) and not _NOT_READY_RE.search(
        line, 0, _MATCH_LINE_CHARS)


def looks_like_prompt(line: str) -> bool:
    """An unterminated last line that waits for an answer: ``[y/N]``,
    ``(y/n)``, ``password:``, ``passphrase``, ``continue?``, ``press
    enter``, ``any key``, or a question mark and a space at its end."""
    return bool(_PROMPT_RE.search(line, max(0, len(line) - _PARTIAL_MAX_BYTES)))


def _zero_stream() -> dict[str, int]:
    return {"offset": 0, "lines": 0, "size": 0, "shown": 0, "sent": 0, "prompt": 0}


def read_waitstate(jobdir: Path) -> dict[str, Any]:
    """What the previous wait on this job reported, per stream: ``offset``
    (bytes its rules read, at a line end), ``lines`` (complete lines before
    it), ``size`` (the end of what it examined: ``offset``, or the spool's
    size when it had caught up, its unterminated last line included),
    ``shown`` (the line count it printed), ``sent`` (the end of what the
    decider could have been sent: complete lines, and an unterminated last
    line only when it looks like a prompt) and ``prompt`` (the spool's size
    when a wait woke with a prompt-looking last line in view, so the same
    prompt does not wake the next wait; 0 when none did); and
    ``deciderAt``, when the decider was last asked. Zeros before any wait.
    A malformed file, or one that claims more bytes than a spool holds,
    reads as zeros for that stream: output is then reported again, never
    skipped."""
    try:
        doc = json.loads((jobdir / WAITSTATE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {}
    if not isinstance(doc, dict) or doc.get("schema") != WAITSTATE_SCHEMA:
        doc = {}
    out: dict[str, Any] = {}
    for name in _STREAMS:
        out[name] = _stream_state(jobdir / name, doc.get(name)) or _zero_stream()
    out["deciderAt"] = _decider_at(doc)
    return out


def _decider_at(doc: Any) -> float | None:
    at = doc.get("deciderAt") if isinstance(doc, dict) else None
    return float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None


def _stream_state(spool: Path, raw: Any) -> dict[str, int] | None:
    """A previous wait's record for one stream, or None when it is not one
    this spool can have produced."""
    if not isinstance(raw, dict):
        return None
    st: dict[str, int] = {}
    for k in ("offset", "lines", "size", "shown", "sent", "prompt"):
        v = raw.get(k, raw.get("size") if k in ("sent", "prompt") else None)
        if type(v) is not int or v < 0:
            return None
        st[k] = v
    try:
        size = spool.stat().st_size
    except OSError:
        return None
    ok = st["offset"] <= st["size"] <= size and st["sent"] <= st["size"] and st["prompt"] <= st["size"]
    return st if ok else None


class _StreamScan:
    """One spool, read forward from where the previous wait stopped.

    ``pos`` is the end of the complete lines the rules have read; ``seen``
    is the end of what this wait has examined: ``pos`` while the scan is
    behind the spool, the spool's size once it has caught up (the unterminated last line is then examined
    too, by the ``input`` rule). A wait reports, counts and records only up
    to ``seen``, so the next wait is never woken by output this one
    reported and nothing this one did not examine is counted as reported.
    The decider is sent less (:meth:`sendable`): never an unterminated last
    line that does not look like a prompt, whose end (the rest of a token
    or a password) may not have been written yet."""

    def __init__(self, path: Path, base: dict[str, int]):
        self.path = path
        self.base = base
        self.pos = base["offset"]  # bytes consumed; at a line end unless one line is huge
        self.lines = base["lines"]  # complete lines before pos
        self.size = base["size"]  # spool size at the latest scan
        self.seen = base["size"]  # end of what this wait (else the previous) examined
        self._at_line_end = self.pos == 0 or self._read(self.pos - 1, self.pos) == b"\n"
        # The end of the last complete line read: what the decider may be sent.
        self.line_end = self.pos if self._at_line_end else min(self.pos, base["sent"])

    def _read(self, start: int, end: int) -> bytes:
        if end <= start:
            return b""
        try:
            with self.path.open("rb") as fh:
                fh.seek(start)
                return fh.read(end - start)
        except OSError:
            return b""

    def advance(self) -> list[tuple[int, str, int, int]]:
        """New complete lines since the last call, as (1-based line number,
        text, start, end), ``start`` and ``end`` being the line's byte
        offsets in the spool (its newline excluded); at most
        ``_SCAN_MAX_BYTES`` are read, the rest waits for the next scan
        (``seen`` then stays at ``pos``)."""
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        self.size = max(size, self.pos)
        chunk = self._read(self.pos, min(self.size, self.pos + _SCAN_MAX_BYTES))
        reached = self.pos + len(chunk) >= self.size
        cut = chunk.rfind(b"\n")
        found: list[tuple[int, str, int, int]] = []
        if cut < 0 and len(chunk) < _SCAN_MAX_BYTES:
            # Only an unterminated last line so far (or nothing): examined
            # by the input rule once the scan has caught up to it.
            self.seen = self.size if reached else self.pos
            return found
        if cut < 0:
            body, parts, ended = chunk, [chunk], False  # one huge line: consume a slice
        else:
            body = chunk[: cut + 1]
            parts, ended = body.split(b"\n")[:-1], True
        at = self.pos
        for raw in parts:
            found.append((self.lines + 1, raw.decode("utf-8", "replace"), at, at + len(raw)))
            at += len(raw) + (1 if ended else 0)
            if ended:
                self.lines += 1
        self.pos += len(body)
        self._at_line_end = ended
        if ended:
            self.line_end = self.pos
        self.seen = self.size if reached else self.pos
        return found

    def behind(self) -> int:
        """Bytes of this stream the scan has not read yet."""
        return max(0, self.size - self.seen)

    def line_text(self, start: int, end: int, redaction: Any) -> str:
        """The spool's bytes ``start`` to ``end`` (one line a rule woke on, or
        the carriage-return piece of it that woke it, at most
        :data:`_STATUS_WINDOW` of it), redacted with the text before it as
        context, as :meth:`new_lines` redacts."""
        before, new = self._split_read(start, min(end, start + _STATUS_WINDOW),
                                       _REDACTION_LOOKBEHIND)
        return _redacted_after(before.decode("utf-8", "replace"),
                               new.decode("utf-8", "replace"), redaction)

    def _last_partial(self) -> str | None:
        """The unterminated last line this wait examined (the scan has
        caught up to it), at most ``_PARTIAL_MAX_BYTES``; else None."""
        if (self.seen != self.size or self.size <= self.pos or not self._at_line_end
                or self.size - self.pos > _PARTIAL_MAX_BYTES):
            return None
        data = self._read(self.pos, self.size)
        if not data or b"\n" in data:
            return None
        return data.decode("utf-8", "replace")

    def partial(self) -> str | None:
        """The unterminated last line, when the scan has caught up to it and
        the spool grew since a wait last woke with a prompt in view; else
        None."""
        if self.size <= self.base["prompt"]:
            return None
        return self._last_partial()

    def prompt_in_view(self) -> bool:
        """Does what this wait examined end with a prompt-looking line?"""
        part = self._last_partial()
        return part is not None and looks_like_prompt(part)

    def sendable(self) -> int:
        """The end of what the decider may be sent: ``seen``, less an
        unterminated last line (or a slice of a huge one) unless it looks
        like a prompt. A secret whose end is not written yet (a URL's
        password before its ``@``, a token cut by the child's buffer) is
        sent only once its line ends, and then masked whole. Never less than
        what an earlier wait could have sent."""
        floor = max(self.line_end, self.base["sent"])
        if self.seen <= floor:
            return self.seen
        return self.seen if self.prompt_in_view() else floor

    def shown(self) -> int:
        """Lines in the spool up to ``seen`` (an unterminated last line
        counts), as ``ctx job`` counts them."""
        n, last = self.lines, (b"\n" if self._at_line_end else b"")
        start = self.pos
        while start < self.seen:
            chunk = self._read(start, min(self.seen, start + (1 << 20)))
            if not chunk:
                break
            n += chunk.count(b"\n")
            last = chunk[-1:]
            start += len(chunk)
        return n + (1 if last != b"\n" else 0)

    def _split_read(self, start: int, end: int, lookbehind: int) -> tuple[bytes, bytes]:
        """``(before, new)``: the spool from ``start`` to ``end`` (``new``),
        with ``start`` moved forward to a UTF-8 character boundary, and up to
        ``lookbehind`` bytes before that boundary (``before``, redaction
        context only)."""
        new = self._read(start, end)
        skip = 0
        while skip < len(new) and (new[skip] & 0xC0) == 0x80:
            skip += 1
        start += skip
        return self._read(max(0, start - lookbehind), start), new[skip:]

    def unseen(self, limit: int, lookbehind: int) -> tuple[str, str]:
        """``(before, new)``: the last ``limit`` bytes of what the decider
        may be sent (:meth:`sendable`) that no earlier wait could have sent
        it (from the previous wait's ``sent``, so a prompt it was sent is
        not sent again), and up to ``lookbehind`` bytes before them, whatever
        an earlier wait reported (``before``: redaction context, never
        sent)."""
        end = self.sendable()
        start = max(self.base["sent"], end - bounds.count(limit))
        if start >= end:
            return "", ""
        before, new = self._split_read(start, end, lookbehind)
        return before.decode("utf-8", "replace"), new.decode("utf-8", "replace")

    def new_lines(self, limit: int, redaction: Any) -> list[tuple[int, str, bool]]:
        """The last ``limit`` lines new to this wait (from the previous
        wait's line end to ``seen``), stripped of control characters and
        redacted with the text before them as context, so a secret an
        earlier wait began to show is masked here too (an unterminated last
        line included). Each is (the spool line it is in, its text, whether
        it starts that line): a carriage return splits one spool line (a
        progress bar's updates) into several lines shown."""
        if limit <= 0 or self.seen <= self.base["offset"]:
            return []
        start = max(self.base["offset"], self.seen - _STATUS_WINDOW)
        before, new = self._split_read(start, self.seen, _REDACTION_LOOKBEHIND)
        if start > self.base["offset"]:
            # The window's first line is likely cut: it becomes context.
            nl = new.find(b"\n")
            first = len(new) if nl < 0 else nl + 1
            before, new = before + new[:first], new[first:]
        text = _redacted_after(before.decode("utf-8", "replace"),
                               new.decode("utf-8", "replace"), redaction)
        rows = text.split("\n")
        if not rows[-1]:
            rows.pop()  # the text ends with a newline
        top = self.shown() - len(rows) + 1  # numbered from the end, where seen is
        shown = [(top + i, piece, j == 0)
                 for i, row in enumerate(rows) for j, piece in enumerate(row.splitlines() or [""])]
        return _tail_of(shown, limit)


def _redacted_after(before: str, text: str, redaction: Any) -> str:
    """``text`` stripped of control characters, with every secret the
    workspace's ``[redaction]`` knows masked, judged together with
    ``before`` (the text just before it, which is never returned)."""
    from ctx.textutil import mask_hits, secret_hits, strip_control

    head, body = strip_control(before), strip_control(text)
    whole = head + body
    hits = secret_hits(whole, len(head), len(whole), policy=redaction)
    return mask_hits(whole, len(head), len(whole), hits) if hits else body


def _write_waitstate(jobdir: Path, scans: dict[str, _StreamScan], decider_at: float | None,
                     *, woke: bool) -> None:
    """Where this wait stopped, per stream: never past what it examined
    (``seen``), so what the next wait treats as new is exactly what this
    one did not report. A prompt-looking last line counts as reported only
    by a wake (``woke``) whose status the agent was woken for, not a ready
    or match wake, which names a line before it: a prompt that appeared too
    late in a wait to wake it, or after such a line, still wakes the next one.
    ``deciderAt`` is the later of this wait's and the one on disk (a wait
    that ran meanwhile may have asked since)."""
    with _job_lock(jobdir):
        doc: dict[str, Any] = {"schema": WAITSTATE_SCHEMA}
        on_disk = _decider_at(_read_json(jobdir / WAITSTATE_NAME))
        stamps = [t for t in (decider_at, on_disk) if t is not None]
        doc["deciderAt"] = max(stamps) if stamps else None
        for name, scan in scans.items():
            prompt = scan.base["prompt"]
            if woke and scan.prompt_in_view():
                prompt = scan.seen
            doc[name] = {"offset": scan.pos, "lines": scan.lines, "size": scan.seen,
                         "shown": scan.shown(), "sent": min(scan.sendable(), scan.seen),
                         "prompt": min(prompt, scan.seen)}
        _atomic_write(jobdir / WAITSTATE_NAME, json.dumps(doc, sort_keys=True).encode("utf-8"))


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _claim_decider(jobdir: Path, min_interval_s: float) -> tuple[bool, float]:
    """Record, before it is sent, that a wait asks the decider now, unless
    a wait on this job (this one, another running beside it, or one that
    was interrupted after asking) did so less than ``min_interval_s`` ago.
    Returns (asked now, when the decider was last asked). Only
    ``deciderAt`` changes: the streams keep the previous wait's record
    until this wait ends."""
    with _job_lock(jobdir):
        doc = _read_json(jobdir / WAITSTATE_NAME)
        if not isinstance(doc, dict) or doc.get("schema") != WAITSTATE_SCHEMA:
            doc = {"schema": WAITSTATE_SCHEMA}
        now = time.time()
        last = _decider_at(doc)
        if last is not None and 0 <= now - last < min_interval_s:
            return False, last
        doc["deciderAt"] = now
        _atomic_write(jobdir / WAITSTATE_NAME, json.dumps(doc, sort_keys=True).encode("utf-8"))
        return True, now


def _growth(jobdir: Path) -> tuple[Any, ...]:
    """Sizes and mtimes of everything a live job writes (spools and rings)."""
    sig: list[Any] = []
    for name in ("stdout", "stderr", "stdout.tail", "stderr.tail"):
        try:
            st = (jobdir / name).stat()
            sig.append((st.st_size, st.st_mtime_ns))
        except OSError:
            sig.append(None)
    return tuple(sig)


def _fmt_s(seconds: float) -> str:
    return f"{seconds:g}"


def _clip_wake(line: str) -> str:
    """One line of job output in a wait status, at the evidence line width."""
    if len(line) <= EVIDENCE_LINE_CHARS:
        return line
    return clip_redacting(line, EVIDENCE_LINE_CHARS - 1) + "…"


def _join_or(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " or " + items[-1]


@dataclass(frozen=True)
class WaitResult:
    """How one :func:`wait_job` ended: ``done`` (finalize and print the
    digest), ``wake`` (``reason`` says why; exit 0) or ``bound`` (exit 124);
    ``status`` is the compact text for the last two."""

    outcome: str
    reason: str | None = None
    status: str = ""


#: The clock the status header's runtime reads (tests pin it).
_status_now = time.time


def wait_job(
    ws: Workspace,
    store: Store,
    job_id: str,
    *,
    bound_s: float | None,
    bound_label: str = "cache-aware slice",
    match: re.Pattern[str] | None = None,
    stall_s: float | None = None,
    until: str | None = None,
    done_only: bool = False,
    lines: int | None = None,
    decider: Any = None,
    wait_slice_s: int = WAIT_SLICE_S,
) -> WaitResult:
    """Block until the job ends, an early-wake rule fires on output new to
    this wait, or ``bound_s`` seconds pass (None: no bound).

    Wake rules, on new output only: ``input`` (the unterminated last line
    looks like a prompt and output has been quiet for 2 s), ``ready`` (a new
    line is a server/watcher-ready line), ``match`` (a new line matches
    ``match``), ``stall`` (no output for ``stall_s`` seconds of this wait),
    and the decider's ``until``, ``attention`` and ``finished`` (P(yes) at
    least its threshold). ``done_only`` drops ``input``, ``ready`` and the
    decider's own questions; what was asked for (``match``, ``stall``,
    ``until``) still applies.

    ``decider`` is a :class:`ctx.config.DeciderPolicy` in ``shadow`` or
    ``on`` mode, or None. It is asked at most once per ``min_interval_s``
    (counted across waits on this job) and only when output grew since it
    was last asked; ``shadow`` records and never wakes; a failure is
    recorded once and ends asking for the rest of this wait, so the wait's
    output is then exactly what it would have been without a decider, but
    for one line that says an ``until`` condition went unjudged. The time
    of a request is recorded before it is sent, so the interval also holds
    for a wait that is interrupted and for waits running side by side.

    On ``wake`` and ``bound`` the position reached is written to
    ``waitstate.json`` (atomically; meta.json stays the supervisor's), so
    the next wait never wakes on output this one reported."""
    jobdir = _job_dir(store, job_id)
    base = read_waitstate(jobdir)
    scans = {n: _StreamScan(jobdir / n, base[n]) for n in _STREAMS}
    decider_at: float | None = base["deciderAt"]
    asked_upto = tuple(base[n]["sent"] for n in _STREAMS)
    deadline = None if bound_s is None else time.monotonic() + max(0.0, bound_s)
    grown, grown_at = _growth(jobdir), time.monotonic()
    next_scan = 0.0
    wake: tuple[str, str] | None = None
    pinned: list[_Pinned] = []  # the lines a ready or match wake woke on
    failed: str | None = None  # the decider's failure category, once it failed
    while True:
        if _ended(jobdir, job_id):
            return WaitResult("done")
        now = time.monotonic()
        final = deadline is not None and now >= deadline
        if final or now >= next_scan:
            next_scan = now + _SCAN_EVERY_S
            sig = _growth(jobdir)
            if sig != grown:
                grown, grown_at = sig, now
            wake, pinned = _scan_rules(scans, match=match, done_only=done_only)
            if wake is None and not done_only:
                wake = _input_rule(jobdir, scans)
            if wake is None and stall_s is not None and now - grown_at >= stall_s:
                wake = ("stall", f"stall: no new output for {_fmt_s(stall_s)}s")
            upto = tuple(scans[n].sendable() for n in _STREAMS)
            # Never at the bound, and never past it: a request gets at most
            # the time left (_decider_window), none when too little is left.
            window = _decider_window(decider, deadline, now) if decider is not None else None
            if (wake is None and not final and window is not None and upto != asked_upto
                    and (decider_at is None
                         or time.time() - decider_at >= float(decider.min_interval_s))):
                # Recorded before it is sent, so an interrupted wait, or one
                # running beside this, still keeps the interval.
                claimed, decider_at = _claim_decider(jobdir, float(decider.min_interval_s))
                if claimed:
                    asked_upto = upto
                    wake, failed = _ask_decider(ws, jobdir, scans, window, until=until,
                                                done_only=done_only)
                    if failed is not None:
                        decider = None  # failed: recorded once; local rules only from here
            if wake is not None or final:
                if _ended(jobdir, job_id):
                    return WaitResult("done")  # it ended while we looked: the digest says more
                break
        time.sleep(_POLL_S)

    meta = _read_meta(jobdir)
    # A ready or match wake names a complete line, never a prompt after it in
    # its status: that prompt is not reported, and the next wait wakes on it.
    _write_waitstate(jobdir, scans, decider_at,
                     woke=wake is not None and wake[0] not in ("ready", "match"))
    if wake is not None:
        head, reason_line, n = f"woke: {wake[0]}", wake[1], _WAKE_LINES
    else:
        # A prompt too new to wake this wait (it must be quiet for 2 s) is
        # in the lines shown: the status says so rather than "no prompt".
        prompt = not done_only and any(
            (part := scans[name].partial()) is not None and looks_like_prompt(part)
            for name in _STREAMS)
        watched = ["completion"] + ([] if done_only else ["ready line"] if prompt
                                    else ["prompt", "ready line"])
        if match is not None:
            watched.append("match")
        reason_line = f"no {_join_or(watched)} in the new output"
        if stall_s is not None:
            reason_line += f", and no {_fmt_s(stall_s)}s without output"
        if prompt:
            reason_line += (f"; the last line looks like a prompt, not quiet for "
                            f"{_fmt_s(_INPUT_QUIET_S)}s yet (the next wait wakes on it once "
                            f"it is)")
        head = f"waited {_fmt_s(max(0.0, bound_s or 0.0))}s ({bound_label})"
        n = _BOUND_LINES
    if until is not None and failed is not None:
        # The one difference from a decider-off wait: --until needs the
        # decider, so the agent is told its condition went unjudged.
        reason_line += (f"\nuntil: not judged: the decider failed ({failed}); "
                        "--match REGEX wakes on a line without it")
    behind = {name: scans[name].behind() for name in _STREAMS}
    if any(behind.values()):
        # The rules read at most _SCAN_MAX_BYTES a scan; what they have not
        # read yet is not counted, shown or recorded as reported here.
        from ctx.textutil import fmt_bytes

        names = ", ".join(name for name in _STREAMS if behind[name])
        reason_line += (f"\nbehind: {fmt_bytes(sum(behind.values()))} of new {names} not read "
                        "yet; the next wait reads on from there")
    if lines is not None:
        n = min(bounds.count(lines), _MAX_STATUS_LINES)
    status = _wait_status(
        jobdir, job_id, meta, scans, head=head, reason_line=reason_line, n_lines=n,
        wait_slice_s=wait_slice_s, redaction=ws.config.redaction, now=_status_now(),
        pinned=pinned if wake is not None else [],
    )
    return WaitResult("wake" if wake else "bound", wake[0] if wake else None, status)


def _last_update(text: str) -> str | None:
    """The last carriage-return update of a line that ends past what the
    rules read of it: what a terminal shows of a progress bar's line, and
    where ``tqdm.write`` or tqdm's logging redirect puts a message after a
    bar has run for a while (one that starts before the limit and ends past
    it included). None for any other line."""
    kept = text.rstrip("\r")
    if len(kept) <= _MATCH_LINE_CHARS:
        return None
    _head, sep, last = kept.rpartition("\r")
    if not sep or not last.strip():
        return None
    return last


def _line_rule(text: str, *, match: re.Pattern[str] | None, done_only: bool,
               whole: bool = True) -> str | None:
    """The rule one line wakes, if any (``match`` before ``ready``). The
    rules read a line's first ``_MATCH_LINE_CHARS`` characters and, in a
    longer line of carriage-return updates, its last update as well; not
    in a slice of a line longer than one read (``whole`` false), whose last
    piece the read may have cut."""
    last = _last_update(text) if whole else None
    views = (text,) if last is None else (text, last)
    if match is not None and any(match.search(v, 0, _MATCH_LINE_CHARS) for v in views):
        return "match"
    if not done_only and any(looks_ready(v) for v in views):
        return "ready"
    return None


#: A line a rule woke on: (stream, line number, start, end byte offsets).
_Pinned = tuple[str, int, int, int]


def _scan_rules(
    scans: dict[str, _StreamScan], *, match: re.Pattern[str] | None, done_only: bool
) -> tuple[tuple[str, str] | None, list[_Pinned]]:
    """Read each stream's new complete lines, all of them (up to
    ``_SCAN_MAX_BYTES``), and return the wake they give, if any, with the
    lines the status shows for it. A line ``--match`` takes wakes before a
    ready line (it was asked for); the first such line (stdout before
    stderr) names the wake, and when more lines would have woken it the
    reason counts them and names the last. Both are shown, wherever they
    are, so a backlog of them costs one wait and none goes unseen; in a line
    of carriage-return updates, the update that woke it (:func:`_waking_piece`)."""
    first: dict[str, tuple[_Pinned, str, bool]] = {}
    last: dict[str, tuple[_Pinned, str, bool]] = {}
    count = {"match": 0, "ready": 0}
    for name in _STREAMS:
        found = scans[name].advance()
        whole = scans[name]._at_line_end  # false: one slice of a line longer than a read
        for lineno, text, start, end in found:
            kind = _line_rule(text, match=match, done_only=done_only, whole=whole)
            if kind is None:
                continue
            count[kind] += 1
            first.setdefault(kind, ((name, lineno, start, end), text, whole))
            last[kind] = ((name, lineno, start, end), text, whole)
    kind = "match" if count["match"] else "ready" if count["ready"] else None
    if kind is None:
        return None, []

    rule_match = match if kind == "match" else None

    def wakes(piece: str) -> bool:
        return _line_rule(piece, match=rule_match, done_only=done_only) == kind

    def pin(hit: tuple[_Pinned, str, bool]) -> _Pinned:
        (name, lineno, start, end), text, whole = hit
        start, end = _waking_piece(scans[name], text, start, end, wakes, whole=whole)
        return (name, lineno, start, end)

    name, lineno = first[kind][0][:2]
    if kind == "match" and match is not None:
        shown = match.pattern
        if len(shown) > 60:
            shown = clip_redacting(shown, 59) + "…"
        reason = f"match: /{shown}/ at {name} line {lineno}"
    else:
        reason = f"ready: {name} line {lineno} matched a server-ready pattern"
    pinned = [pin(first[kind])]
    if count[kind] > 1:
        reason += (f" ({count[kind]} lines matched, the last at "
                   f"{last[kind][0][0]} line {last[kind][0][1]})")
        pinned.append(pin(last[kind]))
    return (kind, reason), pinned


def _waking_piece(scan: _StreamScan, text: str, start: int, end: int,
                  wakes: Callable[[str], bool], *, whole: bool = True) -> tuple[int, int]:
    """The byte range, within one line's ``start`` to ``end``, of its first
    carriage-return piece that ``wakes`` on its own: the update of a
    progress line a rule woke on, or the message ``tqdm.write`` prints at
    the end of the bar's line after clearing it, which the line's first
    ``EVIDENCE_LINE_CHARS`` characters (all a status shows of a line) do
    not reach; past the rules' reach, the line's last update
    (:func:`_last_update`). The whole line when it has no carriage return,
    or when no piece wakes alone."""
    if "\r" not in text:
        return start, end
    line = scan._read(start, end)
    at, chars = start, 0
    for piece, raw in zip(text.split("\r"), line.split(b"\r")):
        if chars >= _MATCH_LINE_CHARS:
            break  # the rules read no further into a line but its last update
        # Only as much of the piece as the rules read of the line.
        if piece and wakes(piece[: _MATCH_LINE_CHARS - chars]):
            return at, at + len(raw)
        at, chars = at + len(raw) + 1, chars + len(piece) + 1
    last = _last_update(text) if whole else None
    if last is not None and wakes(last):
        kept = line.rstrip(b"\r")
        stop = start + len(kept)
        return stop - len(kept.rpartition(b"\r")[2]), stop
    return start, end


def _input_rule(jobdir: Path, scans: dict[str, _StreamScan]) -> tuple[str, str] | None:
    for name in _STREAMS:
        part = scans[name].partial()
        if part is None or not looks_like_prompt(part):
            continue
        meta = _read_meta(jobdir)
        quiet = _quiet_s(jobdir, meta, time.time())
        if quiet is not None and quiet >= _INPUT_QUIET_S:
            return ("input", "input: the last line looks like a prompt")
    return None


#: The shortest decider request worth starting before a wait's bound
#: (``[decider] timeout_ms`` is clamped to at least this, too).
_DECIDER_MIN_MS = 100


def _decider_window(policy: Any, deadline: float | None, now: float) -> Any:
    """``policy`` with ``timeout_ms`` cut to the time left before
    ``deadline`` (a monotonic time; None: no bound), so a request never
    ends after the wait's bound; None when less than
    :data:`_DECIDER_MIN_MS` is left."""
    if deadline is None:
        return policy
    left_ms = (deadline - now) * 1000  # a float: an infinite bound stays infinite
    if not left_ms >= _DECIDER_MIN_MS:
        return None
    if left_ms >= int(policy.timeout_ms):
        return policy
    import dataclasses

    if dataclasses.is_dataclass(policy) and not isinstance(policy, type):
        return dataclasses.replace(policy, timeout_ms=int(left_ms))
    return None  # a policy this cannot shorten: no request that could outlast the bound


def _ask_decider(
    ws: Workspace, jobdir: Path, scans: dict[str, _StreamScan], policy: Any, *,
    until: str | None, done_only: bool,
) -> tuple[tuple[str, str] | None, str | None]:
    """One decider request about the output new to this wait: (a wake or
    None, the failure category when the request failed, else None).
    Imported only here, so a wait with the decider off loads no network
    module.

    Each stream contributes only what no earlier wait could have sent (from
    its recorded ``sent``) up to what the decider may be sent now
    (:meth:`_StreamScan.sendable`), at most ``max_input_bytes`` of it,
    masked with the output before it as redaction context
    (:func:`ctx.decider.mask_after`): a private key or a long token an
    earlier wait began to report is masked, never half sent."""
    from ctx import decider as dmod

    limit = int(policy.max_input_bytes)
    parts = {name: dmod.mask_after(*scans[name].unseen(limit, dmod.CONTEXT_CHARS))
             for name in _STREAMS}
    out, err = parts["stdout"], parts["stderr"]
    text = out
    if err.strip():
        text = (out if not out or out.endswith("\n") else out + "\n") + "[stderr]\n" + err
    meta = _read_meta(jobdir)
    now = time.time()
    command = meta["argv"][0] if meta.get("shell") else " ".join(meta.get("argv") or [])
    framing = dmod.job_framing(command, _runtime_s(meta, now), _quiet_s(jobdir, meta, now) or 0)
    questions = dmod.job_wait_questions(until)
    if done_only:
        questions = {"until": questions["until"]} if until else {}
    if not questions or not text.strip():
        return None, None
    try:
        got = dmod.ask(ws, policy, text, questions, op="job-wait", framing=framing)
    except dmod.DeciderError as exc:  # already recorded, once
        return None, str(exc) or "error"
    if policy.mode != "on":
        return None, None  # shadow: asked and recorded, never acted on
    threshold = float(policy.threshold)
    labels = (
        ("until", "until: the decider judged the condition met"),
        ("attention", "decider: needs attention"),
        ("finished", "decider: finished or ready to continue"),
    )
    for key, label in labels:
        p = (got.answers.get(key) or {}).get("p")
        if key in questions and isinstance(p, (int, float)) and p >= threshold:
            return (key, f"{label} (p={float(p):.2f})"), None
    return None, None


def _wait_status(
    jobdir: Path, job_id: str, meta: dict[str, Any], scans: dict[str, _StreamScan], *,
    head: str, reason_line: str, n_lines: int, wait_slice_s: int, redaction: Any, now: float,
    pinned: list[_Pinned] | None = None,
) -> str:
    """The compact status of a wait that did not end with the job: a pure
    function of meta, the spools up to the last scan, the previous wait's
    state, the outcome and ``now`` (the runtime only). ``pinned`` lines (the
    ones a wake woke on) are shown before a stream's tail when they are not
    in it, each followed by ``…`` where lines between were left out."""
    counts = {n: scans[n].shown() for n in _STREAMS}
    delta = {n: max(0, counts[n] - scans[n].base["shown"]) for n in _STREAMS}
    header = (
        f"[ctx job:{job_id} {meta.get('state', 'unknown')} · {head} · "
        f"runtime {_runtime_s(meta, now)}s · stdout {counts['stdout']} lines "
        f"(+{delta['stdout']}) · stderr {counts['stderr']} lines (+{delta['stderr']})]"
    )
    out = [header, reason_line]
    over = [n for n in _STREAMS if (jobdir / f"{n}.tail").exists()]
    if over:
        out.append(f"capture: capped ({', '.join(over)}): the wake rules see the stored head only")
    new_out = scans["stdout"].new_lines(n_lines, redaction)
    new_err = scans["stderr"].new_lines(n_lines, redaction)
    # stderr gets a third of the lines when stdout has new lines too, and at
    # least one of them whenever any line is shown at all.
    err_share = n_lines if not new_out else n_lines // 3 if n_lines >= 3 else min(n_lines, 1)
    n_err = min(len(new_err), err_share) if n_lines > 0 else 0
    shown_out = _tail_of(new_out, n_lines - n_err)
    shown_err = _tail_of(new_err, n_err)

    def block(name: str, tail: list[tuple[int, str, bool]]) -> list[str]:
        lines = ["  " + _clip_wake(text) for _, text, _ in tail]
        if n_lines <= 0:
            return lines  # --tail 0: no line at all
        # The spool line the tail starts in, and whether it starts there (a
        # carriage return splits a line into several shown); no tail (--tail
        # 1 gave the line to stderr) starts after the last line.
        first, whole = (tail[0][0], tail[0][2]) if tail else (counts[name] + 1, True)
        mine = sorted({p[1]: p for p in (pinned or ()) if p[0] == name
                       and p[1] < (first if whole else first + 1)}.values(), key=lambda p: p[1])
        head_lines: list[str] = []
        for i, (_, lineno, start, end) in enumerate(mine):
            head_lines.append("  " + _clip_wake(scans[name].line_text(start, end, redaction)))
            if i + 1 < len(mine):
                gap = mine[i + 1][1] > lineno + 1
            else:
                gap = first > lineno + 1 or (first == lineno + 1 and not whole)
            if gap:
                head_lines.append("  …")
        return head_lines + lines

    out.extend(block("stdout", shown_out))
    err_lines = block("stderr", shown_err)  # a pinned line too when the tail has none
    if err_lines:
        out.append("stderr:")
        out.extend(err_lines)
    bound = f", at most {wait_slice_s}s" if wait_slice_s > 0 else ""
    out += [
        "next:",
        f"  ctx job {job_id} --wait     # wait again: returns when done or needing attention{bound}",
        f"  ctx job {job_id} --tail 40  # read the live tail",
        f"  ctx job {job_id} --kill     # stop it; finalize what spooled",
    ]
    return "\n".join(out)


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
