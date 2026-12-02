"""Reversible skill quarantine for the ``hierarchical`` surface.

A host that has no per-session switch for its skills (the Antigravity CLI)
can only be given a smaller skill surface by moving skill directories out of
the directory it scans. This module does that, and nothing else, under three
rules:

* **Recorded before moved.** Each move appends a ``ctx.quarantine/v1`` row
  carrying the tree's SHA-256 to an append-only, fsynced ledger *before* the
  directory moves; restore verifies the same hash after moving it back.
* **Never overwrite.** Restore refuses (and reports, never raises) when the
  origin path is occupied by something else; the quarantined copy stays in the
  catalog until the conflict is resolved. Restore is idempotent.
* **One writer.** Every mutation runs under an exclusive ``fcntl`` lock.
  A ``session``-mode quarantine also holds a per-host session lock for the
  life of the launch, so a later launch can tell a live session from a crashed
  one: rows whose session lock is free are stale and are restored.

Layout (see ``catalog_home()``)::

    <catalog>/skills/<origin>--<name>/      quarantined originals
    <catalog>/quarantine/ledger.jsonl       ctx.quarantine/v1 rows
    <catalog>/quarantine/files/<id>         byte-exact backups of swapped files

The ``keep`` set (default ``{"ctx-harness"}``) is never moved.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import shutil
import uuid
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = "ctx.quarantine/v1"
KERNEL_SKILLS = frozenset({"ctx-harness"})
_CLOSED = ("restored", "restored-mismatch", "not-moved", "aborted")

#: hosts whose session lock this process currently holds (set by session()).
_OWNED_SESSIONS: dict[str, int] = {}


# ------------------------------------------------------------------ paths
def catalog_home() -> Path:
    """``ctx.skill_catalog.catalog_home`` when present; the same documented
    formula otherwise ($CTX_CATALOG_HOME, $XDG_DATA_HOME/ctx/catalog,
    ~/.local/share/ctx/catalog)."""
    try:
        from ctx.skill_catalog import catalog_home as _ch
    except ImportError:
        _ch = None
    if _ch is not None:
        return Path(_ch())
    env = os.environ.get("CTX_CATALOG_HOME", "").strip()
    if env:
        return Path(env)
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg) / "ctx" / "catalog"
    return Path.home() / ".local" / "share" / "ctx" / "catalog"


def quarantine_dir() -> Path:
    return catalog_home() / "quarantine"


def ledger_path() -> Path:
    return quarantine_dir() / "ledger.jsonl"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


# ------------------------------------------------------------------ hashing
def _file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def tree_sha256(path: Path) -> str:
    """Deterministic digest of a directory tree (relative paths, permission
    bits, file bytes, symlink targets); a symlink root hashes its target."""
    p = Path(path)
    h = hashlib.sha256()
    if p.is_symlink():
        h.update(b"L\0" + os.readlink(p).encode("utf-8", "surrogateescape"))
        return h.hexdigest()
    if p.is_file():
        h.update(b"F\0" + _file_sha(p).encode())
        return h.hexdigest()
    for dirpath, dirnames, filenames in os.walk(p, followlinks=False):
        dirnames.sort()
        base = Path(dirpath)
        for name in sorted([*dirnames, *filenames]):
            full = base / name
            rel = str(full.relative_to(p)).encode("utf-8", "surrogateescape")
            st = os.lstat(full)
            mode = f"{st.st_mode & 0o7777:o}".encode()
            if full.is_symlink():
                h.update(b"L\0" + rel + b"\0" + os.readlink(full).encode("utf-8", "surrogateescape"))
            elif full.is_dir():
                h.update(b"D\0" + rel + b"\0" + mode)
            else:
                h.update(b"F\0" + rel + b"\0" + mode + b"\0" + _file_sha(full).encode())
            h.update(b"\n")
    return h.hexdigest()


# ------------------------------------------------------------------ locking
@contextlib.contextmanager
def _flock(path: Path, *, blocking: bool = True) -> Iterator[int | None]:
    """Exclusive ``fcntl`` lock on ``path``; yields the fd, or None when
    non-blocking and already held elsewhere."""
    import fcntl

    _private_dir(path.parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                yield None
                return
            raise
        try:
            yield fd
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _mutation_lock():
    return _flock(quarantine_dir() / ".lock")


def _session_lock_path(host: str) -> Path:
    return quarantine_dir() / f"{host}.session.lock"


@contextlib.contextmanager
def session(host: str) -> Iterator[bool]:
    """Hold ``host``'s session lock for one launch. Yields False when another
    live session already holds it (the caller must then refuse to swap)."""
    with _flock(_session_lock_path(host), blocking=False) as fd:
        if fd is None:
            yield False
            return
        _OWNED_SESSIONS[host] = fd
        try:
            yield True
        finally:
            _OWNED_SESSIONS.pop(host, None)


# ------------------------------------------------------------------ ledger
def _append(row: dict[str, Any]) -> None:
    path = ledger_path()
    _private_dir(path.parent)
    new = not path.exists()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(row, sort_keys=True) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    if new:
        with contextlib.suppress(OSError):
            dfd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)


def read_ledger() -> list[dict[str, Any]]:
    try:
        text = ledger_path().read_text(encoding="utf-8")
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue  # a torn final line from a crash; earlier rows still count
        if isinstance(row, dict) and row.get("schema") == SCHEMA:
            rows.append(row)
    return rows


def pending(*, host: str | None = None, mode: str | None = None) -> list[dict[str, Any]]:
    """Open quarantine rows (moved/swapped and not yet restored), oldest first."""
    opened: dict[str, dict[str, Any]] = {}
    for row in read_ledger():
        op = row.get("op", "quarantine")
        rid = str(row.get("id", ""))
        if op == "quarantine":
            opened[rid] = row
        elif op in ("restore", "abort") and row.get("status") in _CLOSED:
            opened.pop(rid, None)
    return [r for r in opened.values()
            if (host is None or r.get("host") == host) and (mode is None or r.get("mode") == mode)]


# ------------------------------------------------------------------ moving
def _move_tree(src: Path, dst: Path, expected: str) -> None:
    """Move within a filesystem by rename; across filesystems copy, verify
    the tree hash, then remove the source. ``dst`` must not exist."""
    if os.path.lexists(dst):
        raise FileExistsError(str(dst))
    try:
        os.rename(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    try:
        if src.is_symlink():
            os.symlink(os.readlink(src), dst)
        else:
            shutil.copytree(src, dst, symlinks=True, copy_function=shutil.copy2)
            shutil.copystat(src, dst)
        if tree_sha256(dst) != expected:
            raise OSError(f"copy of {src} did not verify")
    except BaseException:
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        else:
            shutil.rmtree(dst, ignore_errors=True)
        raise
    if src.is_symlink():
        src.unlink()
    else:
        shutil.rmtree(src)


def _skill_dirs(root: Path) -> list[Path]:
    try:
        kids = sorted(root.iterdir())
    except OSError:
        return []
    return [k for k in kids if not k.name.startswith(".") and k.is_dir()
            and (k / "SKILL.md").is_file()]


def _root_parts(root: Any) -> tuple[str, str, Path]:
    if isinstance(root, (str, os.PathLike)):
        return "unknown", "user", Path(root)
    host = getattr(root, "host", None)
    scope = getattr(root, "scope", None)
    path = getattr(root, "path", None)
    if path is None:
        host, scope, path = root
    return str(host), str(scope), Path(path)


def quarantine(roots: Iterable[Any], *, keep: frozenset[str] = KERNEL_SKILLS,
               mode: str = "persistent") -> list[dict[str, Any]]:
    """Move every non-kept skill directory under ``roots`` into the catalog.

    ``roots`` are ``SkillRoot``-shaped (``host``, ``scope``, ``path``). Returns
    one result per skill: the ledger row plus ``status`` (``moved`` |
    ``refused`` | ``failed``) and ``reason``. Never raises for a single skill."""
    if mode not in ("persistent", "session"):
        raise ValueError(f"mode must be persistent or session, not {mode!r}")
    cat = catalog_home()
    skills_home = cat / "skills"
    out: list[dict[str, Any]] = []
    with _mutation_lock():
        for root in roots:
            host, scope, base = _root_parts(root)
            with contextlib.suppress(OSError):
                if base.resolve().is_relative_to(cat.resolve()):
                    continue  # never quarantine the catalog into itself
            origin = host if scope == "user" else "repo"
            for src in _skill_dirs(base):
                name = src.name
                if name in keep:
                    continue
                dst = skills_home / f"{origin}--{name}"
                row: dict[str, Any] = {
                    "schema": SCHEMA, "op": "quarantine", "kind": "dir",
                    "id": uuid.uuid4().hex[:16], "host": host, "scope": scope,
                    "name": name, "origin_path": str(src.absolute()),
                    "catalog_path": str(dst), "mode": mode,
                }
                if os.path.lexists(dst):
                    out.append({**row, "status": "refused",
                                "reason": f"catalog path {dst} already exists"})
                    continue
                try:
                    row["tree_sha256"] = tree_sha256(src)
                except OSError as exc:
                    out.append({**row, "status": "failed", "reason": f"unreadable: {exc}"})
                    continue
                row["moved_at"] = _now()
                _private_dir(skills_home)
                _append(row)  # recorded BEFORE the move
                try:
                    _move_tree(src, dst, row["tree_sha256"])
                except OSError as exc:
                    _append({"schema": SCHEMA, "op": "abort", "id": row["id"],
                             "status": "aborted", "at": _now(), "reason": str(exc)})
                    out.append({**row, "status": "failed", "reason": str(exc)})
                    continue
                out.append({**row, "status": "moved", "reason": ""})
    return out


def swap_file(path: Path, new_bytes: bytes, *, host: str,
              mode: str = "session") -> dict[str, Any]:
    """Replace ``path`` with ``new_bytes``, keeping a byte-exact backup in the
    catalog under a ledger row; :func:`restore` puts the original back (or
    removes the file when there was none)."""
    path = Path(path)
    with _mutation_lock():
        rid = uuid.uuid4().hex[:16]
        backup = _private_dir(quarantine_dir() / "files") / rid
        absent = not path.exists()
        if not absent:
            shutil.copy2(path, backup)
        row = {"schema": SCHEMA, "op": "quarantine", "kind": "file", "id": rid,
               "host": host, "name": path.name, "origin_path": str(path.absolute()),
               "catalog_path": str(backup), "absent": absent,
               "tree_sha256": None if absent else _file_sha(backup),
               "swapped_sha256": hashlib.sha256(new_bytes).hexdigest(),
               "moved_at": _now(), "mode": mode}
        _append(row)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.ctx-{rid}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(new_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        if not absent:
            shutil.copymode(backup, tmp)
        os.replace(tmp, path)
        return row


# ------------------------------------------------------------------ restore
def _restore_dir(row: dict[str, Any]) -> tuple[str, str]:
    origin, cat = Path(row["origin_path"]), Path(row["catalog_path"])
    expected = row.get("tree_sha256")
    if not os.path.lexists(cat):
        if os.path.lexists(origin) and tree_sha256(origin) == expected:
            return "not-moved", "the move never happened (crash before it); origin intact"
        return "missing", f"quarantined copy {cat} is missing"
    if os.path.lexists(origin):
        return "refused", (f"origin {origin} is occupied; left the quarantined copy at {cat} "
                           "(move one of them aside, then rerun `ctx surface restore`)")
    origin.parent.mkdir(parents=True, exist_ok=True)
    _move_tree(cat, origin, tree_sha256(cat))
    got = tree_sha256(origin)
    if got != expected:
        return "restored-mismatch", f"restored, but tree hash {got[:12]} != recorded {str(expected)[:12]}"
    return "restored", ""


def _restore_file(row: dict[str, Any]) -> tuple[str, str]:
    origin, backup = Path(row["origin_path"]), Path(row["catalog_path"])
    swapped = row.get("swapped_sha256")
    current = _file_sha(origin) if origin.is_file() else None
    if row.get("absent"):
        if current is not None and current != swapped:
            return "refused", f"{origin} changed during the session; left in place"
        with contextlib.suppress(FileNotFoundError):
            origin.unlink()
        return "restored", ""
    if not backup.is_file():
        return "missing", f"backup {backup} is missing"
    if current is not None and current not in (swapped, row.get("tree_sha256")):
        return "refused", (f"{origin} changed during the session; original kept at {backup}")
    tmp = origin.with_name(f".{origin.name}.ctx-restore-{row['id']}")
    shutil.copy2(backup, tmp)
    os.replace(tmp, origin)
    if _file_sha(origin) != row.get("tree_sha256"):
        return "restored-mismatch", "restored bytes do not match the recorded hash"
    with contextlib.suppress(OSError):
        backup.unlink()
    return "restored", ""


def restore(*, host: str | None = None, mode: str | None = None) -> list[dict[str, Any]]:
    """Put every open quarantine row (optionally one host's / one mode's)
    back, newest first. Idempotent: closed rows are skipped, so a second call
    returns []. A ``session`` row whose host session lock is held by another
    live process is skipped (``live-session``), not restored under it."""
    out: list[dict[str, Any]] = []
    with contextlib.ExitStack() as stack, _mutation_lock():
        live: dict[str, bool] = {}
        for row in reversed(pending(host=host, mode=mode)):
            h = str(row.get("host"))
            if row.get("mode") == "session" and h not in _OWNED_SESSIONS:
                if h not in live:
                    fd = stack.enter_context(_flock(_session_lock_path(h), blocking=False))
                    live[h] = fd is None
                if live[h]:
                    out.append({**row, "status": "live-session",
                                "reason": f"a {h} hierarchical session is running"})
                    continue
            try:
                status, reason = (_restore_file(row) if row.get("kind") == "file"
                                  else _restore_dir(row))
            except OSError as exc:
                status, reason = "failed", str(exc)
            _append({"schema": SCHEMA, "op": "restore", "id": row["id"], "status": status,
                     "at": _now(), "reason": reason})
            out.append({**row, "status": status, "reason": reason})
    return out


def render(results: list[dict[str, Any]], verb: str = "restore") -> list[str]:
    """One line per result, bounded; never prints file contents."""
    if not results:
        return [f"ctx surface {verb}: nothing to {verb}"]
    lines = []
    for r in results:
        tail = f" — {r['reason']}" if r.get("reason") else ""
        lines.append(f"  {r['status']:<17} {r.get('host')}:{r.get('name')}  "
                     f"{r.get('origin_path')}{tail}")
    return lines


__all__ = [
    "KERNEL_SKILLS",
    "SCHEMA",
    "catalog_home",
    "ledger_path",
    "pending",
    "quarantine",
    "read_ledger",
    "render",
    "restore",
    "session",
    "swap_file",
    "tree_sha256",
]
