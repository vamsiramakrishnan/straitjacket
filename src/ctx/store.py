"""Content-addressed artifact store (SPEC §12).

Layout (outside the repository by default):

    <XDG_STATE_HOME>/ctx/workspaces/<workspace-id>/
        blobs/sha256/ab/cdef...      immutable content
        manifests/<sha256>.json      invocation / snapshot manifests
        indexes/catalog.sqlite3      short-id lookup, kinds, leases (WAL)
        audit/                       operational telemetry, non-identity

All writes are atomic (temp file + rename); a crash never leaves a partially
published manifest. Operational metadata (timestamps, leases) lives in the
catalog and never participates in content identity.
"""

from __future__ import annotations

from dataclasses import dataclass

from ctx import bounds
from ctx._atomic import atomic_write
from ctx.sessiondir import session_reads_path

import array
import hashlib
import json
import re
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

MIN_ID_DISPLAY = 12

# sha256 hex alphabet — used to gate the resolve_id() range-scan fast path
# (see resolve_id docstring for why a plain LIKE query can't use the index).
_HEX_DIGITS = frozenset("0123456789abcdef")



_BLOB_ID_RE = re.compile(r"\b(?:sha256:)?([0-9a-f]{64})\b")


def _referenced_blobs(node: object, _depth: int = 0) -> set[str]:
    """Every blob id reachable anywhere in a manifest document.

    Structural rather than schema-aware on purpose: a collector that learns
    each manifest kind's blob fields by hand is one new kind away from
    deleting live data, which is exactly what happened to
    ``ctx.investigation/v1``. Depth-bounded so a pathological document cannot
    turn the mark phase into a stack overflow.
    """
    found: set[str] = set()
    if _depth > 16:
        return found
    if isinstance(node, str):
        found.update(_BLOB_ID_RE.findall(node))
    elif isinstance(node, dict):
        for v in node.values():
            found |= _referenced_blobs(v, _depth + 1)
    elif isinstance(node, (list, tuple)):
        for v in node:
            found |= _referenced_blobs(v, _depth + 1)
    return found


from ctx import CtxError


class StoreError(CtxError):
    pass


# How many candidate ids an ambiguity message may name. This message is read
# by an agent, in a tool whose entire purpose is bounding what a model reads:
# every candidate is 64 hex characters, and a 6-character prefix over a large
# catalog can match hundreds, so the uncapped version was an unbounded flood
# emitted BY the flood guard. Enough to disambiguate by eye, never a page.
MAX_AMBIGUOUS_CANDIDATES = 8


class AmbiguousIdError(StoreError):
    def __init__(self, short: str, candidates: list[str]):
        self.candidates = candidates  # full list stays available to callers
        shown = candidates[:MAX_AMBIGUOUS_CANDIDATES]
        joined = "\n  ".join(shown)
        if len(candidates) > len(shown):
            joined += f"\n  … and {len(candidates) - len(shown)} more"
        super().__init__(
            f"ambiguous short id {short!r}; {len(candidates)} candidates:\n  "
            f"{joined}\nuse a longer prefix"
        )


class UnknownIdError(StoreError):
    pass


def default_state_root() -> Path:
    env = os.environ.get("CTX_STATE_HOME")
    if env:
        return Path(env)
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "ctx"


@dataclass(frozen=True)
class StoreLocation:
    """Resolved store placement for one workspace.

    ``backend`` is deliberately user-facing and path-free: doctor and receipts
    can explain why a fallback was selected without leaking a home-directory
    path into model-visible output.
    """

    root: Path
    backend: str
    requested_backend: str
    sticky: bool = False

    @property
    def detail(self) -> str:
        if self.backend == "workspace-local-fallback":
            suffix = "; sticky for retrieval continuity" if self.sticky else ""
            return f"workspace-local fallback{suffix}"
        if self.backend == "workspace-local":
            return "workspace-local backend"
        if self.backend == "explicit":
            return "explicit state backend"
        return "user-state backend"


_STORE_POLICIES: dict[tuple[str, str], tuple[Path, str]] = {}
_STORE_LOCATIONS: dict[tuple[str, str], StoreLocation] = {}
# Maps cache key -> (requested_backend, state_root_str, probed_dir, dir_mode, probe_fn)
_STORE_LOCATION_META: dict[tuple[str, str], tuple[str, str, Path, int | None, Any]] = {}
_FALLBACK_MARKER = "store-backend.json"


def _location_cache_valid(
    key: tuple[str, str],
    backend: str,
    resolved_root: Path | None = None,
) -> bool:
    loc = _STORE_LOCATIONS.get(key)
    meta = _STORE_LOCATION_META.get(key)
    if loc is None or meta is None:
        return False
    prev_backend, prev_state_root, probed_dir, prev_mode, prev_probe_fn = meta
    if prev_backend != backend or prev_probe_fn is not _probe_writable:
        return False
    cur_state_root = str(default_state_root())
    if loc.backend == "user-state":
        if cur_state_root != prev_state_root:
            return False
        if resolved_root is not None and _marker_requests_fallback(resolved_root):
            return False
    try:
        cur_mode = probed_dir.stat().st_mode
    except OSError:
        return False
    return cur_mode == prev_mode


def register_workspace_store(workspace_id: str, workspace_root: Path, backend: str) -> None:
    """Register enough workspace context for lazy, writable store selection.

    Workspace resolution stays read-only.  The first operation that actually
    needs a Store performs the write probe and, if needed, records a sticky
    workspace-local fallback so future processes keep resolving run handles.
    """

    # Invalidate cached location whenever backend policy, state root, sticky
    # fallback marker, target directory mode, or test probe patch changed;
    # otherwise keep the validated location so repeated Store() calls do not
    # pay mkstemp+fsync on every tool hook.
    resolved = workspace_root.resolve()
    key = (workspace_id, str(resolved))
    if not _location_cache_valid(key, backend, resolved):
        _STORE_LOCATIONS.pop(key, None)
        _STORE_LOCATION_META.pop(key, None)
    _STORE_LOCATIONS.pop((workspace_id, ""), None)
    _STORE_LOCATION_META.pop((workspace_id, ""), None)
    # Re-insert so insertion order reflects the most recent registration for
    # legacy callers that omit workspace_root.
    _STORE_POLICIES.pop(key, None)
    _STORE_POLICIES[key] = (resolved, backend)


def _probe_writable(root: Path) -> None:
    """Prove writes work at *root*; mode bits and ``os.access`` are insufficient
    under managed sandboxes and network filesystems."""

    root.mkdir(parents=True, exist_ok=True)
    fd, probe = tempfile.mkstemp(dir=root, prefix=".ctx-write-probe-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(b"ctx")
            fh.flush()
            os.fsync(fh.fileno())
        os.unlink(probe)
    except BaseException:
        # os.fdopen's `with` block already closed fd on the way out (even on
        # exception) -- closing it again here could hit an unrelated fd the OS
        # already recycled for a new open elsewhere.
        try:
            os.unlink(probe)
        except OSError:
            pass
        raise


def _workspace_store_root(workspace_root: Path) -> Path:
    return session_reads_path(workspace_root, "store")


def _fallback_marker(workspace_root: Path) -> Path:
    return session_reads_path(workspace_root, _FALLBACK_MARKER)


def _marker_requests_fallback(workspace_root: Path) -> bool:
    marker = _fallback_marker(workspace_root)
    try:
        value = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return value.get("version") == 1 and value.get("backend") == "workspace-local-fallback"


def _record_fallback(workspace_root: Path) -> None:
    marker = _fallback_marker(workspace_root)
    _atomic_write(
        marker,
        canonical_json({"backend": "workspace-local-fallback", "version": 1}) + b"\n",
    )


def _resolve_store_location(
    workspace_id: str,
    workspace_root: Path | None = None,
) -> StoreLocation:
    if workspace_root is not None:
        key = (workspace_id, str(workspace_root.resolve()))
    else:
        # Legacy caller without workspace_root: pick the most recently
        # registered policy for this workspace_id if one exists.
        matching_keys = [k for k in _STORE_POLICIES if k[0] == workspace_id]
        key = matching_keys[-1] if matching_keys else (workspace_id, "")

    policy = _STORE_POLICIES.get(key)
    cached = _STORE_LOCATIONS.get(key)
    if cached is not None:
        if policy is None:
            meta = _STORE_LOCATION_META.get(key)
            if meta is None or (
                cached.backend == "user-state" and str(default_state_root()) == meta[1]
            ):
                return cached
        elif _location_cache_valid(key, policy[1], policy[0]):
            return cached
        _STORE_LOCATIONS.pop(key, None)
        _STORE_LOCATION_META.pop(key, None)

    if policy is None:
        if workspace_root is not None:
            policy = (workspace_root.resolve(), "user-state")
        else:
            state_root = default_state_root()
            location = StoreLocation(state_root, "user-state", "user-state")
            _STORE_LOCATIONS[key] = location
            _STORE_LOCATION_META[key] = (
                "user-state",
                str(state_root),
                state_root,
                None,
                _probe_writable,
            )
            return location

    resolved_root, requested = policy
    local_root = _workspace_store_root(resolved_root)
    local_workspace_root = local_root / "workspaces" / workspace_id
    state_root_snapshot = str(default_state_root())
    probe_fn = _probe_writable
    probed_dir: Path
    if requested == "local":
        _probe_writable(local_workspace_root)
        probed_dir = local_workspace_root
        location = StoreLocation(local_root, "workspace-local", requested)
    elif _marker_requests_fallback(resolved_root):
        _probe_writable(local_workspace_root)
        probed_dir = local_workspace_root
        location = StoreLocation(
            local_root, "workspace-local-fallback", requested, sticky=True
        )
    else:
        user_root = Path(state_root_snapshot)
        user_ws_root = user_root / "workspaces" / workspace_id
        try:
            _probe_writable(user_ws_root)
            probed_dir = user_ws_root
            location = StoreLocation(user_root, "user-state", requested)
        except OSError as user_state_error:
            try:
                _probe_writable(local_workspace_root)
                _record_fallback(resolved_root)
            except OSError as local_error:
                raise StoreError(
                    "no writable ctx store backend: user-state and workspace-local "
                    f"both failed ({type(user_state_error).__name__}, "
                    f"{type(local_error).__name__})"
                ) from local_error
            probed_dir = local_workspace_root
            location = StoreLocation(local_root, "workspace-local-fallback", requested)

    try:
        probed_mode: int | None = probed_dir.stat().st_mode
    except OSError:
        probed_mode = None
    _STORE_LOCATIONS[key] = location
    _STORE_LOCATION_META[key] = (
        requested,
        state_root_snapshot,
        probed_dir,
        probed_mode,
        probe_fn,
    )
    return location


def effective_store_location(
    workspace_id: str,
    workspace_root: Path | None = None,
) -> StoreLocation:
    """Return the effective location, resolving it on first use."""

    return _resolve_store_location(workspace_id, workspace_root=workspace_root)


def canonical_json(obj: Any) -> bytes:
    """Canonical serialization: sorted keys, no volatile formatting."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _atomic_write(path: Path, data: bytes) -> None:
    atomic_write(path, data, prefix=".tmp-", mode=0o600)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS objects (
    id TEXT PRIMARY KEY,          -- full sha256 hex
    kind TEXT NOT NULL,           -- run | blob | snapshot | search | checkpoint
    created_at REAL NOT NULL,     -- operational only, never in content identity
    meta TEXT NOT NULL DEFAULT '{}'
);
-- Every catalog read of a *kind* is really "the newest N of this kind":
--     SELECT id FROM objects WHERE kind='run' ORDER BY created_at DESC, id LIMIT ?
-- (facts.py, policy.py, repomap.py, installer.py). A plain objects(kind)
-- index answers only the WHERE half: SQLite then sorts every matching row
-- in a temp b-tree just to take the first few. The composite carries the
-- sort order *and* the selected column, so the same query becomes a
-- covering-index seek that stops at the LIMIT. Measured on a 50k-object
-- catalog (4,107 runs, SQLite 3.45.1, EXPLAIN QUERY PLAN in
-- tests/test_store_perf.py):
--     SEARCH objects USING INDEX objects_kind (kind=?) + TEMP B-TREE FOR ORDER BY
--         → 2.213 ms (LIMIT 40) / 2.017 ms (LIMIT 1)
--     SEARCH objects USING COVERING INDEX objects_kind_recent (kind=?)
--         → 0.012 ms (LIMIT 40) / 0.002 ms (LIMIT 1)
-- objects(kind) is a strict prefix of this index, so it is now redundant:
-- every plan it could serve, the composite serves at least as well (the
-- planner picked the composite even while both existed). Keeping both cost
-- 50.4 vs 44.6 us per single-row INSERT and ~0.7 MB per 50k objects, so the
-- old one is dropped. Dropping an index destroys no data and is reversible
-- (an older ctx reopening the same file just recreates it).
CREATE INDEX IF NOT EXISTS objects_kind_recent ON objects(kind, created_at DESC, id);
DROP INDEX IF EXISTS objects_kind;
CREATE TABLE IF NOT EXISTS leases (
    id TEXT NOT NULL,
    reason TEXT NOT NULL,         -- retention | pin | checkpoint
    expires_at REAL,              -- NULL = pinned forever
    PRIMARY KEY (id, reason)
);
CREATE TABLE IF NOT EXISTS artifact_edges (
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    PRIMARY KEY (source, target)
);
CREATE TABLE IF NOT EXISTS turn_usage (
    conversation_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (conversation_id, turn_id)
);
CREATE TABLE IF NOT EXISTS spans (
    span_id TEXT PRIMARY KEY,     -- deterministic: sha256(blob|kind|params)[:10]
    blob TEXT NOT NULL,           -- full blob hash the span addresses
    kind TEXT NOT NULL,           -- region | template
    a INTEGER,                    -- region: first line (1-indexed)
    b INTEGER,                    -- region: last line (inclusive)
    template TEXT,                -- template: masked template string
    note TEXT NOT NULL DEFAULT ''
);
"""


class Store:
    """Per-workspace artifact store. Handles are scoped to the workspace
    (SPEC §12.2); raw store paths are never emitted to the model."""

    def __init__(
        self,
        workspace_id: str,
        state_root: Path | None = None,
        retention_days: int = 30,
        *,
        workspace_root: Path | None = None,
    ):
        self.workspace_id = workspace_id
        self.retention_days = retention_days
        self.workspace_root = workspace_root.resolve() if workspace_root is not None else None
        if state_root is not None:
            self.location = StoreLocation(state_root, "explicit", "explicit")
        elif self.workspace_root is not None:
            try:
                self.location = effective_store_location(
                    workspace_id, workspace_root=self.workspace_root
                )
            except TypeError:
                self.location = effective_store_location(workspace_id)
        else:
            self.location = effective_store_location(workspace_id)
        self.root = self.location.root / "workspaces" / workspace_id
        self.blob_dir = self.root / "blobs" / "sha256"
        self.manifest_dir = self.root / "manifests"
        self.audit_dir = self.root / "audit"
        for d in (self.blob_dir, self.manifest_dir, self.root / "indexes", self.audit_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._db_path = self.root / "indexes" / "catalog.sqlite3"
        self._db: sqlite3.Connection | None = None
        # In-process cache of parsed line-index arrays, keyed by full blob
        # hash. Safe because blobs are immutable/content-addressed and the
        # index is a pure function of blob bytes — measured: repeatedly
        # calling line_index()/read_blob_lines() on the same blob within one
        # process was re-reading and re-parsing the on-disk .idx sidecar
        # every time (~520-620 us/call on a 20 MB blob's index, dominating
        # the whole read_blob_lines call), even though nothing had changed.
        self._line_index_cache: dict[str, array.array] = {}

    # ------------------------------------------------------------- catalog
    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            # Several agent branches can touch the same catalog at once.  The
            # sqlite busy timeout covers ordinary statements, but WAL/schema
            # initialization can still race before that connection is fully
            # configured.  Retry only the explicit lock class; every other
            # database error remains immediate and visible.
            for attempt in range(5):
                conn = sqlite3.connect(self._db_path, timeout=10)
                try:
                    conn.execute("PRAGMA busy_timeout=10000")
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                    conn.executescript(_SCHEMA)
                except sqlite3.OperationalError as error:
                    conn.close()
                    if "locked" not in str(error).lower() or attempt == 4:
                        raise
                    time.sleep(0.025 * (2**attempt))
                    continue
                self._db = conn
                break
        return self._db

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def _register(self, obj_id: str, kind: str, meta: dict[str, Any]) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO objects (id, kind, created_at, meta) VALUES (?,?,?,?)",
                (obj_id, kind, time.time(), json.dumps(meta, sort_keys=True)),
            )

    # --------------------------------------------------------------- blobs
    def blob_path(self, blob_hash: str) -> Path:
        return self.blob_dir / blob_hash[:2] / blob_hash[2:]

    def put_blob(self, data: bytes) -> str:
        h = hashlib.sha256(data).hexdigest()
        path = self.blob_path(h)
        if not path.exists():
            _atomic_write(path, data)
        self._register(h, "blob", {"bytes": len(data)})
        return h

    def put_blob_from_file_with_meta(self, src: Path) -> tuple[str, int, int, bytes]:
        """Stream-hash a spooled capture file into the blob store and collect
        byte count, line count, and first 8 KiB in one read pass."""
        hasher = hashlib.sha256()
        size = 0
        lines = 0
        last = b"\n"
        head_parts: list[bytes] = []
        head_rem = 8192
        with src.open("rb") as fh:
            while chunk := fh.read(1 << 20):
                hasher.update(chunk)
                size += len(chunk)
                lines += chunk.count(b"\n")
                last = chunk[-1:]
                if head_rem > 0:
                    piece = chunk[:head_rem]
                    head_parts.append(piece)
                    head_rem -= len(piece)
        if last not in (b"\n", b""):
            lines += 1
        head = b"".join(head_parts)
        h = hasher.hexdigest()
        path = self.blob_path(h)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
            os.close(fd)
            try:
                import shutil

                shutil.copyfile(src, tmp)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        self._register(h, "blob", {"bytes": size})
        return h, size, lines, head

    def put_blob_from_file(self, src: Path) -> tuple[str, int]:
        """Stream-hash a spooled capture file into the blob store."""
        h, size, _, _ = self.put_blob_from_file_with_meta(src)
        return h, size

    def _missing_id_message(self, label: str, short: str) -> str:
        msg = (
            f"no {label} matches id {short!r} in this workspace; it was "
            "either never captured here, or `ctx gc` / the retention window "
            "has already collected it. Re-capture the evidence "
            "(`ctx run -- <command>`); `ctx pin <handle>` keeps an artifact "
            "past retention next time"
        )
        if self.location.backend in ("workspace-local", "workspace-local-fallback"):
            msg += (
                " (store backend is workspace-local, so handles from other "
                "linked worktrees are not shared; set [store] backend = "
                "'user-state' to share across worktrees)"
            )
        return msg

    def get_blob(self, blob_hash: str) -> bytes:
        path = self.blob_path(self.resolve_id(blob_hash, kinds=("blob",)))
        try:
            return path.read_bytes()
        except FileNotFoundError:
            raise UnknownIdError(
                self._missing_id_message("blob", blob_hash[:MIN_ID_DISPLAY])
            ) from None

    # ----------------------------------------------------------- manifests
    def put_manifest(self, manifest: dict[str, Any], kind: str) -> str:
        """Content-address a manifest. The ``id`` field is derived from the
        canonical bytes of the manifest without it."""
        body = {k: v for k, v in manifest.items() if k != "id"}
        h = hashlib.sha256(canonical_json(body)).hexdigest()
        manifest = dict(body)
        manifest["id"] = f"sha256:{h}"
        _atomic_write(self.manifest_dir / f"{h}.json", canonical_json(manifest))
        self._register(h, kind, {})
        # Time-bounded retention lease (SPEC §12.3): keeps the artifact alive
        # for the retention window; pins/checkpoints extend indefinitely.
        self.lease(h, "retention", ttl_days=self.retention_days)
        return h

    def get_manifest(self, manifest_id: str) -> dict[str, Any]:
        full = self.resolve_id(manifest_id)
        path = self.manifest_dir / f"{full}.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise UnknownIdError(
                self._missing_id_message("manifest", manifest_id[:MIN_ID_DISPLAY])
            ) from None

    # -------------------------------------------------------- line indexes
    def line_index(self, blob_hash: str) -> "array.array":
        """Byte offsets of line starts for a blob, built lazily and cached on
        disk (plus an in-process cache; see ``_line_index_cache`` above).
        Enables O(1) line slicing without decoding the whole blob."""
        blob_hash = blob_hash.removeprefix("sha256:")
        cached = self._line_index_cache.get(blob_hash)
        if cached is not None:
            return cached
        idx_path = self.root / "indexes" / "lines" / blob_hash[:2] / (blob_hash[2:] + ".idx")
        arr = array.array("Q")
        if idx_path.is_file():
            arr.frombytes(idx_path.read_bytes())
            self._line_index_cache[blob_hash] = arr
            return arr
        data = self.get_blob(blob_hash)
        arr.append(0)
        pos = data.find(b"\n")
        while pos != -1:
            arr.append(pos + 1)
            pos = data.find(b"\n", pos + 1)
        if arr[-1] != len(data):
            arr.append(len(data))  # sentinel: end of final unterminated line
        _atomic_write(idx_path, arr.tobytes())
        self._line_index_cache[blob_hash] = arr
        return arr

    def read_blob_lines(self, blob_hash: str, start: int, end: int) -> bytes:
        """Read lines [start, end] (1-indexed, inclusive) via the line index,
        touching only the needed byte range of the blob file."""
        blob_hash = blob_hash.removeprefix("sha256:")
        idx = self.line_index(blob_hash)
        n_lines = max(0, len(idx) - 1)
        # bounds.span, not min(end, n_lines): a negative `end` survived that
        # clamp and idx[end] wrapped around to dump most of the blob
        # (ctx.bounds). An empty span is empty, never a suffix.
        window = bounds.span(start, end, n_lines)
        if window is None:
            return b""
        start, end = window
        try:
            path = self.blob_path(self.resolve_id(blob_hash, kinds=("blob",)))
            with path.open("rb") as fh:
                fh.seek(idx[start - 1])
                return fh.read(idx[end] - idx[start - 1])
        except FileNotFoundError:
            # gc sweeps blobs but not their indexes/lines/*.idx sidecars, so a
            # collected blob can still HAVE a line index -- line_index()
            # succeeds, the open() then does not, and the caller saw a raw
            # FileNotFoundError where every other missing-object path raises
            # the documented UnknownIdError (which the CLI maps to exit 2).
            raise UnknownIdError(
                self._missing_id_message("blob", blob_hash[:MIN_ID_DISPLAY])
            ) from None

    # ------------------------------------------------------------- lookups
    def resolve_id(self, short: str, kinds: tuple[str, ...] | None = None) -> str:
        """Expand a short id; refuse ambiguity (SPEC §6.1).

        Measured (50k-object catalog): a plain ``id LIKE 'prefix%'`` never
        used the covering index on ``id`` here — SQLite's LIKE-to-range
        rewrite only fires when the pattern is unaffected by ASCII case
        folding, and our ids are lowercase hex (a-f *are* case-folded), so
        it fell back to a full index scan (~3.2 ms/lookup). All ids are
        exactly 64 lowercase-hex characters, so a hex-only short prefix can
        be turned into an explicit ``id >= lo AND id < hi`` range — provably
        equivalent to the LIKE for this alphabet (see
        tests/test_store_perf.py) and index-seekable (~6 µs/lookup, ~500x).
        Non-hex input (never a real id, but tolerated rather than rejected)
        falls back to the original LIKE scan unchanged.

        The optional ``kind`` filter is applied in Python after the id
        lookup rather than as an SQL ``AND kind IN (...)``: with the filter
        in SQL, the planner preferred the secondary ``objects_kind`` index
        over the id range/index, undoing the win above. A prefix match is
        always a handful of rows at most, so the Python-side filter is free.

        (Re-measured when ``objects_kind`` was replaced by the composite
        ``objects_kind_recent``: the planner now stays on the id index even
        with the kind filter written in SQL. The Python-side filter is kept
        anyway — it costs nothing on a handful of rows and does not depend
        on which secondary index happens to exist or on planner statistics.)
        """
        short = short.removeprefix("sha256:").lower()
        if len(short) == 64:
            return short
        if len(short) < 6:
            raise StoreError(f"id prefix too short: {short!r} (need ≥6 hex chars)")
        if all(c in _HEX_DIGITS for c in short):
            hi = short[:-1] + chr(ord(short[-1]) + 1)
            rows = self.db.execute(
                "SELECT id, kind FROM objects WHERE id >= ? AND id < ? ORDER BY id",
                (short, hi),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT id, kind FROM objects WHERE id LIKE ? ORDER BY id", (short + "%",)
            ).fetchall()
        if kinds:
            rows = [r for r in rows if r[1] in kinds]
        ids = [r[0] for r in rows]
        if not ids:
            raise UnknownIdError(self._missing_id_message("object", short))
        if len(ids) > 1:
            raise AmbiguousIdError(short, ids)
        return ids[0]

    # -------------------------------------------------------------- leases
    def lease(self, obj_id: str, reason: str, ttl_days: int | None) -> None:
        expires = None if ttl_days is None else time.time() + ttl_days * 86400
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO leases (id, reason, expires_at) VALUES (?,?,?)",
                (obj_id, reason, expires),
            )

    def link_artifacts(self, source: str, value: object) -> None:
        """Declare immutable artifact dependencies for transitive retention.

        Opaque blobs stay opaque. Publishers of structured artifacts supply
        their reference-bearing document; GC need not guess JSON or parse code.
        Republishing can add retention roots but never removes prior edges.
        """
        source = source.removeprefix("blob:").removeprefix("sha256:")
        source = self.resolve_id(source, kinds=("blob",))
        targets = _referenced_blobs(value) - {source}
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO artifact_edges(source,target) VALUES (?,?)",
                                [(source, target) for target in targets])

    def pin(self, obj_id: str) -> None:
        self.lease(self.resolve_id(obj_id), "pin", ttl_days=None)

    def gc(self, retention_days: int, *, override_retention: bool = False) -> dict[str, int]:
        """Mark-and-sweep over leases and pins. Blobs referenced by any live
        manifest survive. Never touches objects with a pin.

        ``override_retention`` marks a horizon the USER supplied explicitly
        (``ctx gc --retention-days N``) rather than the workspace default.
        It exists because those are different claims:

        * By default a ``retention`` lease -- minted at write time from the
          configured policy -- protects its object even past the recency
          cutoff. That is deliberate and pinned by
          tests/test_pr1_review_fixes.py.
        * But it made the FLAG advisory. `ctx gc --retention-days 0`, which
          admin.py documents as "collect everything already expired", left
          every freshly-written manifest alive behind a 30-day lease it had
          minted for itself moments earlier -- the user's explicit horizon
          losing to the default it was written to override.

        So an explicit horizon overrides retention leases and an implicit one
        does not. Pins (NULL expiry) and checkpoint leases are never
        overridden either way: those are protection someone asked for, not a
        default policy being retuned.
        """
        now = time.time()
        cutoff = now - retention_days * 86400
        live: set[str] = set()
        # Every unexpired lease keeps its object alive — pins (NULL expiry)
        # and time-bounded retention/checkpoint leases alike. Expired leases
        # no longer protect anything.
        # `retention` leases are EXCLUDED here: they were minted at write
        # time from the Store's configured retention_days, so honouring them
        # made this argument advisory. `ctx gc --retention-days 0` -- which
        # admin.py documents as "collect everything already expired" -- left
        # every freshly-written manifest alive behind a 30-day lease it had
        # minted for itself moments earlier. The horizon this call was GIVEN
        # is the horizon it uses, and `recent` below applies it uniformly.
        #
        # Pins (NULL expiry) and checkpoint leases are untouched: those are
        # explicit protection someone asked for, not a default policy the
        # caller is overriding.
        lease_sql = "SELECT id FROM leases WHERE (expires_at IS NULL OR expires_at > ?)"
        if override_retention:
            lease_sql += " AND reason != 'retention'"
        leased = {r[0] for r in self.db.execute(lease_sql, (now,))}
        recent = {
            r[0]
            for r in self.db.execute("SELECT id FROM objects WHERE created_at >= ?", (cutoff,))
        }
        live |= leased | recent
        # Mark blobs referenced by live manifests. Discovery is STRUCTURAL:
        # every sha256-shaped string anywhere in the document counts as a
        # reference. This used to read exactly two hand-maintained places --
        # manifest["streams"][*]["blob"] and manifest["blob"] -- so any
        # manifest kind that carried its blobs elsewhere was invisible to the
        # mark phase. A bug bash confirmed the consequence: gc() deleted blobs
        # still referenced by a LIVE ctx.investigation/v1 manifest, which is
        # data loss, and the field list would have had to grow by hand for
        # every future kind. Over-marking is the safe direction for a
        # collector -- an extra live id merely survives a cycle.
        pending = list(live)
        visited = set()
        while pending:
            mid = pending.pop()
            if mid in visited:
                continue
            visited.add(mid)
            references = {r[0] for r in self.db.execute(
                "SELECT target FROM artifact_edges WHERE source=?", (mid,))}
            mpath = self.manifest_dir / f"{mid}.json"
            if mpath.is_file():
                try:
                    manifest = json.loads(mpath.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    manifest = {}
                references |= _referenced_blobs(manifest)
            live |= references
            pending.extend(references - visited)
        removed_blobs = removed_manifests = 0
        # Files are unlinked eagerly per object (unchanged); the two catalog
        # DELETEs are batched into one transaction with executemany instead
        # of a `with self.db:` commit per dead object — measured 3.7x on a
        # 50k-object catalog with ~25k dead (3973 ms -> 1061 ms), since each
        # commit was paying its own transaction/WAL overhead. End state
        # (surviving vs removed objects, return value) is unchanged; only
        # the number of commits shrinks.
        dead_ids: list[str] = []
        candidates = self.db.execute("SELECT id, kind FROM objects").fetchall()
        # Re-query recency here, right before deciding deadness, to close the window
        # between mark (`recent` above) and sweep: an object written in between --
        # like a concurrent put_blob -- is still within retention and must survive.
        recent_now = {
            r[0]
            for r in self.db.execute("SELECT id FROM objects WHERE created_at >= ?", (cutoff,))
        }
        for row in candidates:
            obj_id, kind = row
            if obj_id in live or obj_id in recent_now:
                continue
            if kind == "blob":
                p = self.blob_path(obj_id)
                if p.exists():
                    p.unlink()
                removed_blobs += 1
            else:
                p = self.manifest_dir / f"{obj_id}.json"
                if p.exists():
                    p.unlink()
                removed_manifests += 1
            dead_ids.append(obj_id)
        if dead_ids:
            params = [(i,) for i in dead_ids]
            with self.db:
                self.db.executemany("DELETE FROM objects WHERE id=?", params)
                self.db.executemany("DELETE FROM leases WHERE id=?", params)
                self.db.executemany("DELETE FROM artifact_edges WHERE source=?", params)
        return {"blobs_removed": removed_blobs, "manifests_removed": removed_manifests}

    # --------------------------------------------------------------- spans
    @staticmethod
    def span_id_for(blob_hash: str, kind: str, *params: object) -> str:
        """Deterministic span identity: a pure function of the artifact bytes'
        hash plus the span parameters — replayable across sessions, machines,
        and re-digests (unlike a TTL'd cache token)."""
        blob_hash = blob_hash.removeprefix("sha256:")
        seed = "|".join([blob_hash, kind, *(str(p) for p in params)])
        return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:10]

    def register_span(
        self,
        blob_hash: str,
        kind: str,
        *,
        a: int | None = None,
        b: int | None = None,
        template: str | None = None,
        note: str = "",
    ) -> str:
        blob_hash = blob_hash.removeprefix("sha256:")
        params = (a, b) if kind in ("region", "bytes", "messages", "messages_from") else (template,)
        sid = self.span_id_for(blob_hash, kind, *params)
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO spans (span_id, blob, kind, a, b, template, note) "
                "VALUES (?,?,?,?,?,?,?)",
                (sid, blob_hash, kind, a, b, template, note),
            )
        return sid

    def get_span(self, span_id: str) -> dict[str, Any]:
        row = self.db.execute(
            "SELECT span_id, blob, kind, a, b, template, note FROM spans WHERE span_id = ?",
            (span_id.strip(),),
        ).fetchone()
        if row is None:
            raise UnknownIdError(
                f"unknown span {span_id!r} in this workspace; span tokens come "
                "from digests — re-run the digest or use --lines coordinates"
            )
        return {
            "span_id": row[0], "blob": row[1], "kind": row[2],
            "a": row[3], "b": row[4], "template": row[5], "note": row[6],
        }

    # ----------------------------------------------------- per-turn budget
    def add_turn_tokens(self, conversation_id: str, turn_id: str, tokens: int) -> int:
        """Track cumulative retrieval tokens for a turn; returns new total."""
        with self.db:
            self.db.execute(
                "INSERT INTO turn_usage (conversation_id, turn_id, tokens) VALUES (?,?,?) "
                "ON CONFLICT(conversation_id, turn_id) DO UPDATE SET tokens = tokens + ?",
                (conversation_id, turn_id, tokens, tokens),
            )
        row = self.db.execute(
            "SELECT tokens FROM turn_usage WHERE conversation_id=? AND turn_id=?",
            (conversation_id, turn_id),
        ).fetchone()
        return int(row[0])
