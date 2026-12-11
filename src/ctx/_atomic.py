"""Stdlib-only, leaf atomic file writer with data and directory fsync.

Kept strictly free of ``ctx`` imports and heavy stdlib modules (no ``typing``,
``pathlib``, or ``tempfile`` at module scope) so hook-reachable modules such as
:mod:`ctx.store` can import it with negligible startup cost.
"""

from __future__ import annotations

import os


def fsync_dir(directory: str | os.PathLike[str]) -> None:
    """Best-effort fsync of ``directory`` so a rename inside it is durable.

    POSIX only; silently ignored on platforms or filesystems where opening or
    fsyncing a directory descriptor is unsupported.
    """
    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(os.fspath(directory), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _apply_mode(fd: int, path: str, mode: int) -> None:
    if hasattr(os, "fchmod"):
        os.fchmod(fd, mode)
    else:
        os.chmod(path, mode)


def _open_unique_temp(
    parent: str, prefix: str, suffix: str, mode: int | None
) -> tuple[int, str]:
    """Create a unique same-directory temporary file via ``O_CREAT | O_EXCL``."""
    create_mode = 0o600 if mode is None else mode
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    pid = os.getpid()
    for _ in range(64):
        name = f"{prefix}{pid}-{os.urandom(8).hex()}{suffix}"
        candidate = os.path.join(parent, name)
        try:
            fd = os.open(candidate, flags, create_mode)
        except FileExistsError:
            continue
        return fd, candidate
    raise FileExistsError(f"could not allocate unique temp file in {parent}")


def atomic_write(
    path: str | os.PathLike[str],
    data: bytes | str,
    *,
    prefix: str = ".tmp-",
    suffix: str = "",
    mode: int | None = None,
    encoding: str = "utf-8",
    fsync_file: bool = True,
    fsync_directory: bool = True,
    temp_path: str | os.PathLike[str] | None = None,
) -> None:
    """Atomically write ``data`` (bytes or text) to ``path``.

    Writes to a temporary file in ``path``'s parent directory, flushes and
    (when ``fsync_file`` is True) ``os.fsync``s the file descriptor, replaces
    ``path`` via ``os.replace``, and (when ``fsync_directory`` is True) fsyncs
    the parent directory. On any failure before ``os.replace`` completes, the
    temporary file is unlinked and the original error is re-raised so the
    previous generation at ``path`` remains intact.

    Callers that require a deterministic temp filename (such as a per-thread
    suffix) may pass ``temp_path`` explicitly; otherwise a unique file with
    ``prefix``/``suffix`` is allocated in the same directory.
    """
    target = os.fspath(path)
    parent = os.path.dirname(target) or "."
    payload = data.encode(encoding) if isinstance(data, str) else data
    os.makedirs(parent, exist_ok=True)

    if temp_path is not None:
        tmp = os.fspath(temp_path)
        try:
            with open(tmp, "wb") as fh:
                if mode is not None:
                    _apply_mode(fh.fileno(), tmp, mode)
                fh.write(payload)
                fh.flush()
                if fsync_file:
                    os.fsync(fh.fileno())
            os.replace(tmp, target)
            if fsync_directory:
                fsync_dir(parent)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return

    fd, tmp = _open_unique_temp(parent, prefix, suffix, mode)
    fd_owned = True
    try:
        if mode is not None:
            _apply_mode(fd, tmp, mode)
        fh = os.fdopen(fd, "wb")
        fd_owned = False
        with fh:
            fh.write(payload)
            fh.flush()
            if fsync_file:
                os.fsync(fh.fileno())
        os.replace(tmp, target)
        if fsync_directory:
            fsync_dir(parent)
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
