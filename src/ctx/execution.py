"""Birth-time capture runner (SPEC §6.2, §7).

Output is spooled to disk as it streams — it never accumulates in process
memory and never reaches the model before it is content-addressed.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ctx import safegit
from ctx._proc import exit_status, wait_or_kill
from ctx.capture import capture_process, command_cap
from ctx.gitstatus import changed_paths
from ctx.sessiondir import LEDGER_DIR_NAME
from ctx.store import Store
from ctx.textutil import decode_stream
from ctx.workspace import Workspace


from ctx import CtxError


class ExecutionError(CtxError):
    pass


@dataclass
class CaptureResult:
    manifest_id: str
    manifest: dict[str, Any]


def _count_lines(path: Path) -> int:
    lines = 0
    last = b"\n"
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            lines += chunk.count(b"\n")
            last = chunk[-1:]
    if last not in (b"\n", b""):
        lines += 1
    return lines


def stream_entries(
    store: Store, paths: dict[str, Path], capture: dict[str, Any] | None = None
) -> dict[str, dict[str, Any]]:
    """Spool files → the manifest's ``streams`` block (R7).

    Content-addresses each spool and describes it: blob ref, byte and line
    counts, and the media type / encoding sniffed from its first 8 KiB. Both
    the foreground runner and the background finalizer produce this block,
    and it has to agree byte for byte or the same captured output would get
    two different manifest ids.

    An empty stream is reported as ``text/plain`` + ``utf-8`` rather than
    whatever :func:`ctx.textutil.decode_stream` says about zero bytes, so a
    command that wrote nothing to stderr does not acquire a media type.

    ``capture`` maps a stream name to its :class:`ctx.capture.CappedSpool`
    block when that stream passed the cap. The block is recorded only then,
    so a capture under the cap keeps its manifest byte for byte. ``bytes``
    and ``lines`` always describe the stored blob; the block carries the
    whole stream's exact counts and where the dropped middle was.
    """
    streams: dict[str, dict[str, Any]] = {}
    with_meta = getattr(store, "put_blob_from_file_with_meta", None)
    for name, path in paths.items():
        if with_meta is not None:
            blob_hash, size, lines, head = with_meta(path)
        else:
            blob_hash, size = store.put_blob_from_file(path)
            with path.open("rb") as fh:
                head = fh.read(8192)
            lines = _count_lines(path)
        _, encoding, media_type = decode_stream(head if size else b"")
        streams[name] = {
            "blob": f"sha256:{blob_hash}",
            "bytes": size,
            "lines": lines,
            "mediaType": media_type if size else "text/plain",
            "encoding": encoding if size else "utf-8",
        }
        block = (capture or {}).get(name)
        if block:
            streams[name]["capture"] = dict(block)
    return streams


def invocation_manifest(
    ws: Workspace,
    *,
    cwd: str,
    argv: list[str],
    shell: bool,
    exit_code: int | None,
    signal: str | None,
    timed_out: bool,
    streams: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """An unpublished ``ctx.invocation/v1`` manifest (R7).

    One definition of the shape. ``ctx.jobs.finalize_job`` used to carry its
    own copy with a comment promising it was "exactly the shape
    run_capture produces" — which is the promise this function keeps by
    construction. It matters: manifest identity is the sha256 of these fields,
    so a background run and an identical foreground run must land on the same
    id, and the digest layer must find the same keys either way.

    The ``digest`` block is a PLACEHOLDER. It keeps the schema shape stable
    for the intermediate publish; :func:`update_manifest_digest` replaces it
    with the real profile/policy/focus/bytes identity before the final one.
    """
    return {
        "schema": "ctx.invocation/v1",
        "workspaceId": ws.workspace_id,
        "cwd": cwd,
        "argv": list(argv),
        "shell": bool(shell),
        "result": {
            "exitCode": exit_code,
            "signal": signal,
            "timedOut": timed_out,
        },
        "streams": streams,
        "source": {
            "gitHead": ws.git.head if ws.git else None,
            "worktreeHash": _worktree_hash(ws),
        },
        "digest": {
            "profile": "text/v1",
            "policy": "default/v1",
            "focusHash": focus_hash(None),
            "bytesHash": "sha256:" + "0" * 64,
        },
    }


def _isolated_child_env(
    ws: Workspace, workdir: Path, env: dict[str, str] | None
) -> dict[str, str]:
    """Build child process environment with non-git ancestor ceiling isolation.

    When neither ``workdir`` nor ``ws.root`` is itself a git repository, git
    commands invoked inside ``workdir`` would otherwise walk up to an unrelated
    host or harness ancestor ``.git`` and leak parent commit history into tool
    captures. Setting ``GIT_CEILING_DIRECTORIES`` to ``workdir``'s parent stops
    git's upward traversal at ``workdir`` while leaving git workspaces untouched.
    """
    child_env = dict(os.environ if env is None else env)
    child_env.setdefault("GIT_DISCOVERY_ACROSS_FILESYSTEM", "0")
    try:
        wd_res = workdir.resolve()
        root_res = ws.root.resolve()
        if ws.git is None and not (wd_res / ".git").exists() and not (root_res / ".git").exists():
            ceil_parts = [str(wd_res.parent)]
            if wd_res.parent.parent != wd_res.parent:
                ceil_parts.append(str(wd_res.parent.parent))
            existing = child_env.get("GIT_CEILING_DIRECTORIES", "").strip()
            if existing:
                ceil_parts.append(existing)
            child_env["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(ceil_parts)
    except Exception:
        pass
    return child_env


def _normalize_focus(focus: str | None) -> str:
    if not focus:
        return ""
    return " ".join(focus.lower().split())


def focus_hash(focus: str | None) -> str:
    return "sha256:" + hashlib.sha256(_normalize_focus(focus).encode("utf-8")).hexdigest()


def run_capture(
    ws: Workspace,
    argv: list[str],
    *,
    cwd: str | None = None,
    shell: bool = False,
    timeout: float | None = 600.0,
    store: Store | None = None,
    stdin_bytes: bytes | None = None,
    record_argv: list[str] | None = None,
    output_bytes: int | None = None,
    runtime=None,
    operation_key: str | None = None,
    cancelled=None,
    env: dict[str, str] | None = None,
) -> CaptureResult:
    """Execute a command, streaming stdout/stderr into distinct immutable
    blobs, and publish a ``ctx.invocation/v1`` manifest.

    ``stdin_bytes`` is spooled to disk and fed as the child's stdin (never a
    pipe, so no deadlock and no size limit). ``record_argv`` substitutes the
    manifest's model-visible argv when the executed argv carries a
    host-specific absolute path (e.g. ``sys.executable``) that must never
    appear in manifests or digests.
    """
    if not argv:
        raise ExecutionError("empty command")
    store = store or Store(ws.workspace_id, workspace_root=ws.root)

    if runtime is not None:
        if not operation_key:
            raise ExecutionError("durable command execution needs an operation key")
        def execute(allowance):
            from ctx.task_runtime import OperationResult
            capture = run_capture(ws, argv, cwd=cwd, shell=shell, timeout=allowance,
                store=store, stdin_bytes=stdin_bytes, record_argv=record_argv,
                output_bytes=runtime.limits.capture_bytes if output_bytes is None else output_bytes,
                cancelled=runtime.cancelled, env=env)
            result = capture.manifest["result"]
            return OperationResult({"manifest_id": capture.manifest_id, "manifest": capture.manifest},
                succeeded=not any(result.get(k) for k in ("timedOut", "outputLimited", "cancelled")))
        inputs = {
            "argv": argv, "cwd": cwd or ".", "shell": shell,
            "workspace": hashlib.sha256(str(ws.root.resolve()).encode()).hexdigest(),
            "stdin": hashlib.sha256(stdin_bytes or b"").hexdigest()}
        if env is not None:
            from ctx.store import canonical_json
            inputs["environmentHash"] = hashlib.sha256(canonical_json(env)).hexdigest()
        result = runtime.perform(operation_key, "command.run", inputs, execute,
            kind="execute", timeout=timeout)
        return CaptureResult(**result)

    if output_bytes is not None:
        if shell:
            raise ExecutionError("bounded task commands use explicit argv, not a shell")
        return _run_limited(ws, store, argv, cwd=cwd, timeout=timeout,
                            stdin_bytes=stdin_bytes, output_bytes=output_bytes,
                            record_argv=record_argv, cancelled=cancelled, env=env)

    workdir = ws.confine(cwd or ".", must_exist=True)
    rel_cwd = ws.relativize(workdir) or "."
    child_env = _isolated_child_env(ws, workdir, env)

    if shell:
        if len(argv) != 1:
            raise ExecutionError("--shell mode takes exactly one command string")
        from ctx._proc import shell_popen_args

        popen_args, popen_shell = shell_popen_args(argv[0])
    else:
        popen_args, popen_shell = argv, False

    tmpdir = Path(tempfile.mkdtemp(prefix="ctx-cap-"))
    out_path = tmpdir / "stdout"
    err_path = tmpdir / "stderr"
    in_path: Path | None = None
    if stdin_bytes is not None:
        in_path = tmpdir / "stdin"
        in_path.write_bytes(stdin_bytes)
    timed_out = False
    was_cancelled = False

    def stop_requested():
        nonlocal was_cancelled
        was_cancelled = bool(cancelled())
        return was_cancelled

    def wait(proc):
        if cancelled is not None:
            return wait_or_kill(proc, timeout, cancelled=stop_requested)
        return wait_or_kill(proc, timeout)

    try:
        in_fh = in_path.open("rb") if in_path is not None else None
        try:
            try:
                # Both streams go through capped spools (ctx.capture): at
                # most [store] max_capture_bytes is stored per command.
                outcome = capture_process(
                    popen_args,
                    out_path=out_path,
                    err_path=err_path,
                    cap_bytes=command_cap(ws.config.store.max_capture_bytes),
                    wait=wait,
                    cwd=workdir,
                    shell=popen_shell,
                    stdin=in_fh if in_fh is not None else subprocess.DEVNULL,
                    start_new_session=True,
                    env=child_env,
                )
            except FileNotFoundError as e:
                raise ExecutionError(f"command not found: {argv[0]}") from e
        finally:
            if in_fh is not None:
                in_fh.close()
        proc = outcome["proc"]
        timed_out = outcome["waited"]

        exit_code, sig_name = exit_status(proc.returncode)
        streams = stream_entries(store, {"stdout": out_path, "stderr": err_path},
                                 capture=outcome["capture"])
    finally:
        for p in (out_path, err_path) + ((in_path,) if in_path is not None else ()):
            try:
                p.unlink()
            except OSError:
                pass
        try:
            tmpdir.rmdir()
        except OSError:
            pass

    manifest = invocation_manifest(
        ws,
        cwd=rel_cwd,
        argv=list(record_argv if record_argv is not None else argv),
        shell=shell,
        exit_code=exit_code,
        signal=sig_name,
        timed_out=timed_out,
        streams=streams,
    )
    if was_cancelled:
        manifest["result"]["cancelled"] = True
    if outcome["outputLimited"]:
        manifest["result"]["outputLimited"] = True
    manifest_id = store.put_manifest(manifest, kind="run")
    manifest["id"] = f"sha256:{manifest_id}"
    return CaptureResult(manifest_id=manifest_id, manifest=manifest)


def _run_limited(ws, store, argv, *, cwd, timeout, stdin_bytes, output_bytes, record_argv, cancelled, env=None):
    """Bound both pipes before publication. Overflow is an execution failure."""
    from ctx.semantic.worker import CommandWorker
    if isinstance(output_bytes, bool) or not isinstance(output_bytes, int) or not 1 <= output_bytes <= 8 * 1024 * 1024:
        raise ExecutionError("output_bytes must be 1..8388608")
    workdir = ws.confine(cwd or ".", must_exist=True)
    child_env = _isolated_child_env(ws, workdir, env)
    result = CommandWorker(argv, cwd=workdir, env=child_env, stderr_bytes=output_bytes, cancelled=cancelled)(
        stdin_bytes or b"", timeout=600 if timeout is None else timeout, response_bytes=output_bytes)
    if result.error == "launch_failed":
        raise ExecutionError("command could not be launched")
    streams = {}
    for name, data in (("stdout", result.stdout), ("stderr", result.stderr)):
        _, encoding, media_type = decode_stream(data[:8192])
        streams[name] = {"blob": "sha256:" + store.put_blob(data), "bytes": len(data),
            "lines": data.count(b"\n") + int(bool(data) and not data.endswith(b"\n")),
            "mediaType": media_type, "encoding": encoding}
    code, signal = exit_status(result.returncode)
    manifest = invocation_manifest(ws, cwd=ws.relativize(workdir) or ".",
        argv=record_argv or argv, shell=False, exit_code=code, signal=signal,
        timed_out=result.error == "timeout", streams=streams)
    manifest["result"]["outputLimited"] = result.error == "output_limit"
    manifest["result"]["cancelled"] = result.error == "cancelled"
    mid = store.put_manifest(manifest, kind="run")
    manifest["id"] = "sha256:" + mid
    return CaptureResult(mid, manifest)


def _worktree_hash(ws: Workspace) -> str | None:
    """Stable hash of dirty-state summary; None for non-git workspaces."""
    if ws.git is None:
        return None
    out = safegit.run(ws.root, "status", "--porcelain", timeout=15)
    if isinstance(out, safegit.Refusal) or out.returncode != 0:
        return None
    return "sha256:" + hashlib.sha256(out.stdout).hexdigest()


# Bookkeeping directory excluded from the generation walk: the reflex/session
# ledgers mutate on every scored command, so including them would bump the
# generation on our own writes and confirm nothing, ever.
# Bound on the untracked-file walk. Ignored trees (node_modules, venvs) never
# appear in porcelain, so real workspaces sit far below this; the cap only
# guards pathological unignored trees. Deterministic: the walk is sorted, and
# hitting the cap folds the total count into the hash instead of the tail.
_GENERATION_MAX_UNTRACKED = 4096


def generation_hash(ws_root: Any) -> str | None:
    """Source-state generation (docs/EDC.md §8): the operational identity of
    the worktree at a scoring moment.

    ``sha256`` over the raw ``git status --porcelain`` bytes PLUS, for every
    untracked file (each ``?? `` entry per :mod:`ctx.gitstatus`, recursed
    through untracked directories), its ``(relative path, size, mtime_ns)``
    triple in sorted
    path order. The untracked triples are the §8.2 fix for the
    untracked-content trap: porcelain lists ``?? file`` regardless of
    content, so edits to just-created unstaged files (the dominant
    spec-driven-creation pattern — exactly the spec3 workload) never change
    :func:`_worktree_hash` and would confirm false starvations. Size+mtime_ns
    is legal here because generations are OPERATIONAL identity (did the
    source plausibly change between two runs?), never content identity —
    manifest identity stays :func:`_worktree_hash`, unchanged.

    Hot-path discipline: callers (the reflex arc) invoke this LAZILY, only at
    scoring moments (an intervention being recorded, an equivalent/narrower
    rerun being classified) — never per command. Fail-open by contract:
    non-git roots, git errors, and IO problems all return None (unknown
    generation), never raise.
    """
    if ws_root is None:
        return None
    try:
        root = Path(ws_root)
        if not (root / ".git").exists():
            return None
        out = safegit.run(root, "status", "--porcelain", timeout=15)
        if isinstance(out, safegit.Refusal) or out.returncode != 0:
            return None
        h = hashlib.sha256(out.stdout)
        untracked: list[Path] = []
        rels = changed_paths(
            out.stdout, untracked_only=True, exclude_top=LEDGER_DIR_NAME
        )
        for rel in rels:
            p = root / rel
            if rel.endswith("/") or p.is_dir():
                # Porcelain lists an untracked directory as ONE entry; walk
                # it, or edits inside would be invisible to the generation.
                for sub in sorted(p.rglob("*")):
                    if sub.is_file():
                        untracked.append(sub)
            elif p.is_file():
                untracked.append(p)
        for p in sorted(untracked)[:_GENERATION_MAX_UNTRACKED]:
            try:
                rel_str = str(p.relative_to(root))
            except ValueError:
                rel_str = str(p)
            try:
                st = p.stat()
                h.update(
                    f"\x00{rel_str}\x00{st.st_size}\x00{st.st_mtime_ns}".encode(
                        "utf-8", "replace"
                    )
                )
            except OSError:
                h.update(f"\x00{rel_str}\x00gone".encode("utf-8", "replace"))
        if len(untracked) > _GENERATION_MAX_UNTRACKED:
            h.update(f"\x00capped:{len(untracked)}".encode("utf-8"))
        return "sha256:" + h.hexdigest()
    except Exception:
        return None


def update_manifest_digest(
    store: Store, manifest: dict[str, Any], digest_meta: dict[str, str]
) -> tuple[str, dict[str, Any]]:
    """Publish the final manifest with its digest identity. Content identity
    covers artifact bytes + normalized invocation + profile/policy/focus."""
    body = {k: v for k, v in manifest.items() if k != "id"}
    body["digest"] = digest_meta
    new_id = store.put_manifest(body, kind="run")
    body["id"] = f"sha256:{new_id}"
    return new_id, body


def snapshot_file(store: Store, ws: Workspace, rel_path: str, *, max_bytes: int | None = None) -> dict[str, Any]:
    """Snapshot-on-read: pin the current bytes of a workspace file so later
    ``get`` operations remain stable even if the working tree changes."""
    full = ws.confine(rel_path, must_exist=True)
    if not full.is_file():
        raise ExecutionError(f"not a file: {rel_path}")
    # Two paths, two jobs: `full` is where the bytes come from, `asked` is
    # what the caller asked about. They differ for a symlink, and recording
    # the resolved one filed link.py's snapshot under a.py -- so
    # `ctx q 'corpus --changed | outline'` printed the target twice and the
    # symlink's own name not at all.
    asked = ws.relativize_as_asked(rel_path)
    # Ignored by EITHER name: a link is excluded if its own name is excluded
    # or if it points at something excluded. Refusing more is always safe.
    for candidate in (asked, ws.relativize(full)):
        if ws.is_ignored(candidate):
            is_git_meta = candidate == ".git" or candidate.startswith(".git/") or "/.git/" in candidate
            hint = " (git metadata is protected by built-in policy)" if is_git_meta else ""
            raise ExecutionError(
                f"path is excluded from capture by policy: {candidate}{hint}"
            )
    if max_bytes is None:
        data = full.read_bytes()
    else:
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
            raise ExecutionError("snapshot max_bytes must be a positive integer")
        with full.open("rb") as stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ExecutionError("snapshot exceeds max_bytes")
    blob_hash = store.put_blob(data)
    _, encoding, media_type = decode_stream(data[:8192] if data else b"")
    manifest = {
        "schema": "ctx.snapshot/v1",
        "workspaceId": ws.workspace_id,
        "path": asked,
        "blob": f"sha256:{blob_hash}",
        "bytes": len(data),
        "lines": data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1),
        "mediaType": media_type if data else "text/plain",
        "encoding": encoding if data else "utf-8",
        "source": {"gitHead": ws.git.head if ws.git else None},
    }
    mid = store.put_manifest(manifest, kind="snapshot")
    manifest["id"] = f"sha256:{mid}"
    return manifest
