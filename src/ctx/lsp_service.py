"""Private local LSP broker: one serialized server per workspace/configuration.

The socket accepts bounded semantic requests, never shell commands or edits.
Only the owning OS user can connect. No network listener or model call is used.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

from urllib.parse import unquote, urlparse

from ctx.lsp import Client, DEFAULT_TIMEOUT_S, LspError, _pos, _rel_of, _sites

MAX_MESSAGE = 8 * 1024 * 1024
_SHADOW_MAX_FILES = 32
_SHADOW_MAX_FILE_BYTES = 2 * 1024 * 1024
_SHADOW_MAX_TOTAL_BYTES = 4 * 1024 * 1024
_SUPPORTED_OPERATIONS = frozenset({
    'definition', 'references', 'hover', 'diagnostics',
    'rename', 'actions', 'cached_diagnostics', 'caller_diagnostics',
    'shadow_diagnostics', 'explore_symbol',
})


def _read(sock, count):
    result = bytearray()
    while len(result) < count:
        part = sock.recv(count - len(result))
        if not part:
            raise LspError("LSP broker closed the connection")
        result.extend(part)
    return bytes(result)


def _receive(sock):
    size = struct.unpack("!I", _read(sock, 4))[0]
    if size > MAX_MESSAGE:
        raise LspError("LSP broker message exceeds 8 MiB")
    return json.loads(_read(sock, size))


def _receive_or_eof(sock):
    """Receive one framed JSON message, or None if the peer closed cleanly with 0 bytes."""
    header = bytearray()
    while len(header) < 4:
        part = sock.recv(4 - len(header))
        if not part:
            if not header:
                return None
            raise LspError("LSP broker closed the connection")
        header.extend(part)
    size = struct.unpack("!I", bytes(header))[0]
    if size > MAX_MESSAGE:
        raise LspError("LSP broker message exceeds 8 MiB")
    return json.loads(_read(sock, size))


def _send(sock, value):
    data = json.dumps(value).encode()
    if len(data) > MAX_MESSAGE:
        raise LspError("LSP broker message exceeds 8 MiB")
    sock.sendall(struct.pack("!I", len(data)) + data)


_LSP_ENV_ALLOWLIST = (
    "PATH",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "PYENV_VERSION",
    "PYTHONPATH",
    "PYTHONHOME",
    "GOPATH",
    "GOMODCACHE",
    "GOROOT",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "RUSTUP_TOOLCHAIN",
    "NODE_PATH",
    "NVM_DIR",
    "JAVA_HOME",
    "HOME",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
)


def _address(root: Path, argv: list[str]) -> Path:
    directory = Path(tempfile.gettempdir()) / f"ctx-lsp-{os.getuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    stat = directory.lstat()
    if directory.is_symlink() or stat.st_uid != os.getuid() or stat.st_mode & 0o077:
        raise LspError("LSP socket directory must be private to the current user")
    # Hash, never persist, only LSP-relevant toolchain/config environment values.
    # Unrelated per-turn harness/gateway vars (BRANCHYARD_*, AIPLEX_*,
    # ANTHROPIC_*, PWD, etc.) must reuse the same warm broker.
    env_items = sorted(
        (k, v)
        for k, v in os.environ.items()
        if k in _LSP_ENV_ALLOWLIST or k.startswith("CTX_LSP_")
    )
    identity = [
        str(root.resolve()),
        argv,
        env_items,
        Path(__file__).read_bytes().hex(),
        Path(__file__).with_name('lsp.py').read_bytes().hex(),
    ]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
    return directory / (key + '.sock')


def _is_excluded(ws, rel_asked: str, rel_real: str | None = None) -> bool:
    from ctx.read_delta import is_secret_or_internal_rel

    if ws.is_ignored(rel_asked) or is_secret_or_internal_rel(rel_asked):
        return True
    if rel_real is not None and (ws.is_ignored(rel_real) or is_secret_or_internal_rel(rel_real)):
        return True
    return False


def _validate_target(root: Path, rel: str):
    from ctx.workspace import WorkspaceError, resolve_workspace

    ws = resolve_workspace(str(root))
    try:
        resolved = ws.confine(rel, must_exist=True)
    except WorkspaceError as exc:
        raise LspError(str(exc)) from None
    rel_asked = ws.relativize_as_asked(rel)
    rel_real = ws.relativize(resolved)
    if _is_excluded(ws, rel_asked, rel_real):
        raise LspError(f'path excluded by policy: {rel_asked}')
    return ws, resolved, rel_real


def _valid_changed_paths(value) -> list[str] | None:
    if isinstance(value, list) and value and all(isinstance(p, str) and p for p in value):
        return value
    return None


_CONFIG_FILENAMES = frozenset({
    ".gitignore", ".ctxignore", "ctx.toml", "pyproject.toml",
    "setup.py", "setup.cfg", "tsconfig.json", "jsconfig.json",
    "package.json", "Cargo.toml", "go.mod", "go.sum",
})
from ctx.sessiondir import LEDGER_DIR_NAME

_IGNORED_JOURNAL_DIRS = frozenset({
    LEDGER_DIR_NAME, ".git", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".venv", "node_modules",
})
_MAX_INOTIFY_DIRS = 4096
_MAX_JOURNAL_DIRTY = 2048
_INOTIFY_HEADER = struct.Struct("iIII")


def _load_inotify_libc():
    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        libc.inotify_init1.argtypes = [ctypes.c_int]
        libc.inotify_init1.restype = ctypes.c_int
        libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        libc.inotify_add_watch.restype = ctypes.c_int
        libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        libc.inotify_rm_watch.restype = ctypes.c_int
        return libc
    except (OSError, AttributeError):
        return None


class ChangeJournal:
    """Bounded workspace change journal for incremental broker refreshes."""

    _IN_MODIFY = 0x00000002
    _IN_ATTRIB = 0x00000004
    _IN_CLOSE_WRITE = 0x00000008
    _IN_MOVED_FROM = 0x00000040
    _IN_MOVED_TO = 0x00000080
    _IN_CREATE = 0x00000100
    _IN_DELETE = 0x00000200
    _IN_DELETE_SELF = 0x00000400
    _IN_MOVE_SELF = 0x00000800
    _IN_Q_OVERFLOW = 0x00004000
    _IN_IGNORED = 0x00008000
    _IN_DONT_FOLLOW = 0x02000000
    _IN_ISDIR = 0x40000000
    _WATCH_MASK = (
        _IN_MODIFY | _IN_ATTRIB | _IN_CLOSE_WRITE
        | _IN_MOVED_FROM | _IN_MOVED_TO | _IN_CREATE | _IN_DELETE
        | _IN_DELETE_SELF | _IN_MOVE_SELF | _IN_DONT_FOLLOW
    )
    _DIR_TRIGGER_MASK = _IN_CREATE | _IN_DELETE | _IN_MOVED_FROM | _IN_MOVED_TO
    _IN_NONBLOCK = getattr(os, "O_NONBLOCK", 0o4000)
    _IN_CLOEXEC = getattr(os, "O_CLOEXEC", 0o2000000)

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self._libc = _load_inotify_libc()
        self._fd: int | None = None
        self._wd_to_rel: dict[int, str] = {}
        self._dir_to_wd: dict[str, int] = {}
        self._dirty: set[str] = set()
        self.needs_full_refresh = True
        self.watching = False
        if self._libc is not None:
            fd = int(self._libc.inotify_init1(self._IN_NONBLOCK | self._IN_CLOEXEC))
            if fd >= 0:
                self._fd = fd
                self.watching = True

    def close(self) -> None:
        fd = self._fd
        self._fd = None
        self.watching = False
        self._wd_to_rel.clear()
        self._dir_to_wd.clear()
        self._dirty.clear()
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _add_dir(self, directory: Path) -> bool:
        if self._fd is None or self._libc is None:
            return False
        if directory.is_symlink() or not directory.is_dir():
            return True
        try:
            resolved = directory.resolve()
            rel = resolved.relative_to(self.root).as_posix()
        except (OSError, ValueError):
            return False
        if rel == ".":
            rel = ""
        if rel in self._dir_to_wd:
            return True
        if len(self._dir_to_wd) >= _MAX_INOTIFY_DIRS:
            return False
        wd = int(self._libc.inotify_add_watch(
            self._fd, os.fsencode(resolved), self._WATCH_MASK
        ))
        if wd < 0:
            return False
        self._dir_to_wd[rel] = wd
        self._wd_to_rel[wd] = rel
        return True

    def seed_and_reset(self, directories: set[Path]) -> None:
        """Register watches for non-excluded directories after a full scan."""
        self._consume_events()
        self._dirty.clear()
        if self._fd is None:
            self.watching = False
            self.needs_full_refresh = True
            return
        candidates: set[Path] = {self.root}
        for d in directories:
            cur = d
            while cur.is_relative_to(self.root):
                candidates.add(cur)
                if cur == self.root:
                    break
                cur = cur.parent
        ok = True
        for d in sorted(candidates):
            if not self._add_dir(d):
                ok = False
                break
        self._consume_events()
        self._dirty.clear()
        self.watching = ok
        self.needs_full_refresh = not ok

    def _consume_events(self) -> None:
        if self._fd is None:
            self.needs_full_refresh = True
            return
        while True:
            try:
                buf = os.read(self._fd, 65536)
            except BlockingIOError:
                break
            except OSError:
                self.watching = False
                self.needs_full_refresh = True
                break
            if not buf:
                break
            pos = 0
            mv = memoryview(buf)
            total = len(buf)
            while pos + _INOTIFY_HEADER.size <= total:
                wd, mask, _cookie, length = _INOTIFY_HEADER.unpack_from(mv, pos)
                end = min(total, pos + _INOTIFY_HEADER.size + length)
                raw_name = bytes(mv[pos + _INOTIFY_HEADER.size : end])
                pos = end
                name = raw_name.split(b"\x00", 1)[0].decode("utf-8", "surrogateescape")
                if mask & self._IN_Q_OVERFLOW:
                    self.needs_full_refresh = True
                    continue
                base_rel = self._wd_to_rel.get(wd)
                if mask & self._IN_IGNORED:
                    self._wd_to_rel.pop(wd, None)
                    if base_rel is not None:
                        self._dir_to_wd.pop(base_rel, None)
                    self.needs_full_refresh = True
                    continue
                if mask & (self._IN_DELETE_SELF | self._IN_MOVE_SELF):
                    self.needs_full_refresh = True
                    continue
                if (mask & self._IN_ISDIR) and (mask & self._DIR_TRIGGER_MASK):
                    if name in _IGNORED_JOURNAL_DIRS:
                        continue
                    self.needs_full_refresh = True
                    continue
                if name in _CONFIG_FILENAMES:
                    self.needs_full_refresh = True
                    continue
                if base_rel is not None and name:
                    rel = f"{base_rel}/{name}" if base_rel else name
                    self._dirty.add(rel)
                    if len(self._dirty) > _MAX_JOURNAL_DIRTY:
                        self.needs_full_refresh = True

    def drain(self) -> tuple[set[str], bool]:
        """Drain pending filesystem events; return (dirty_rel_paths, needs_full_refresh)."""
        if not self.watching:
            return set(), True
        self._consume_events()
        dirty = set(self._dirty)
        self._dirty.clear()
        return dirty, self.needs_full_refresh


def _uri_is_symlink(uri: str) -> bool:
    if not uri.startswith("file://"):
        return False
    try:
        return Path(unquote(urlparse(uri).path)).is_symlink()
    except OSError:
        return True


@dataclass(frozen=True, slots=True)
class _ShadowTarget:
    rel: str
    path: Path
    uri: str
    language: str
    shadow_text: str
    was_open: bool
    orig_version: int | None
    orig_text: str | None
    cached_before: dict | None


def _dispatch_shadow_diagnostics(client: Client, request: dict) -> dict:
    from ctx.read_delta import safe_workspace_rel
    from ctx.skeleton import language_for
    from ctx.workspace import WorkspaceError

    raw_rel = request.get('rel')
    if raw_rel is not None:
        _validate_target(client.root, raw_rel)

    raw_files = request.get('files')
    if not isinstance(raw_files, list) or not raw_files:
        raise LspError('shadow_diagnostics requires a non-empty files list')
    if len(raw_files) > _SHADOW_MAX_FILES:
        raise LspError(f'shadow_diagnostics exceeds the {_SHADOW_MAX_FILES}-file limit')

    max_caller_files = request.get('max_caller_files', 8)
    if type(max_caller_files) is not int or not 0 <= max_caller_files <= 32:
        raise LspError('shadow_diagnostics max_caller_files must be an integer between 0 and 32')

    raw_timeout = request.get('timeout', 3.0)
    if (
        isinstance(raw_timeout, bool)
        or not isinstance(raw_timeout, (int, float))
        or not 0 < float(raw_timeout) <= 120
    ):
        raise LspError('timeout must be greater than 0 and at most 120 seconds')
    budget = min(float(raw_timeout), float(client.timeout))

    # Validate every target before mutating any client state.
    validated_specs: list[tuple[str, Path, str, str, str]] = []
    seen_uris: set[str] = set()
    total_shadow_bytes = 0
    ws = None
    for entry in raw_files:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get('path'), str)
            or not entry['path']
            or not isinstance(entry.get('text'), str)
        ):
            raise LspError('shadow_diagnostics file entries require path and text strings')
        raw_path = entry['path']
        shadow_text = entry['text']
        ws, resolved, rel_real = _validate_target(client.root, raw_path)
        rel_asked = ws.relativize_as_asked(raw_path)
        if rel_asked != rel_real or (client.root / rel_asked).is_symlink() or resolved.is_symlink():
            raise LspError(f'shadow target is a symlink: {rel_asked}')
        if not resolved.is_file():
            raise LspError(f'shadow target is not a file: {rel_real}')
        if resolved.stat().st_size > _SHADOW_MAX_FILE_BYTES:
            raise LspError(f'shadow target exceeds the 2 MiB LSP limit: {rel_real}')
        text_bytes = len(shadow_text.encode('utf-8'))
        if text_bytes > _SHADOW_MAX_FILE_BYTES:
            raise LspError(f'shadow text exceeds the 2 MiB LSP limit: {rel_real}')
        total_shadow_bytes += text_bytes
        if total_shadow_bytes > _SHADOW_MAX_TOTAL_BYTES:
            raise LspError('shadow_diagnostics exceeds the 4 MiB total shadow limit')
        uri = resolved.as_uri()
        if uri in seen_uris:
            raise LspError(f'duplicate shadow target: {rel_real}')
        seen_uris.add(uri)
        validated_specs.append((rel_real, resolved, uri, language_for(rel_real) or '', shadow_text))

    assert ws is not None

    # Validate optional caller queries before mutating client state.
    raw_caller_positions = request.get('caller_positions')
    parsed_caller_positions: list[tuple[str, Path, str, int, int]] = []
    seen_pos: set[tuple[str, int, int]] = set()
    if raw_caller_positions is not None:
        if not isinstance(raw_caller_positions, list):
            raise LspError('shadow_diagnostics caller_positions must be a list')
        for entry in raw_caller_positions:
            if len(parsed_caller_positions) >= 8:
                break
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get('path'), str)
                or not entry['path']
            ):
                raise LspError('shadow_diagnostics caller_positions entries require a path')
            p_ws, p_resolved, p_rel = _validate_target(client.root, entry['path'])
            p_asked = p_ws.relativize_as_asked(entry['path'])
            if p_asked != p_rel or (client.root / p_asked).is_symlink() or p_resolved.is_symlink():
                raise LspError(f'caller position target is a symlink: {p_asked}')
            p_uri = p_resolved.as_uri()
            p_lang = language_for(p_rel) or ''
            if 'positions' in entry:
                raw_pairs = entry.get('positions')
                if not isinstance(raw_pairs, list):
                    raise LspError('caller_positions positions must be a list of [line, col] pairs')
                for pair in raw_pairs:
                    if len(parsed_caller_positions) >= 8:
                        break
                    if (
                        not isinstance(pair, (list, tuple))
                        or len(pair) != 2
                        or type(pair[0]) is not int
                        or type(pair[1]) is not int
                        or pair[0] < 1
                        or pair[1] < 1
                    ):
                        raise LspError('caller_positions must use positive [line, col] integers')
                    key = (p_uri, pair[0], pair[1])
                    if key not in seen_pos:
                        seen_pos.add(key)
                        parsed_caller_positions.append((p_uri, p_resolved, p_lang, pair[0], pair[1]))
            else:
                ln, col = entry.get('line'), entry.get('col')
                if type(ln) is not int or type(col) is not int or ln < 1 or col < 1:
                    raise LspError('caller_positions entries require positive integer line and col')
                key = (p_uri, ln, col)
                if key not in seen_pos:
                    seen_pos.add(key)
                    parsed_caller_positions.append((p_uri, p_resolved, p_lang, ln, col))

    raw_extra_callers = request.get('extra_callers')
    if raw_extra_callers is not None and not isinstance(raw_extra_callers, list):
        raise LspError('shadow_diagnostics extra_callers must be a list')

    # Snapshot pre-shadow client state before pushing any overlay.
    pre_existing_open_uris: set[str] = set(client.documents.keys())
    pre_cached_all: dict[str, dict | None] = {
        u: client.cached_diagnostic_report(u) for u in pre_existing_open_uris
    }
    targets: list[_ShadowTarget] = []
    for rel_real, resolved, uri, lang, shadow_text in validated_specs:
        prev = client.documents.get(uri)
        targets.append(
            _ShadowTarget(
                rel=rel_real,
                path=resolved,
                uri=uri,
                language=lang,
                shadow_text=shadow_text,
                was_open=prev is not None,
                orig_version=prev[0] if prev is not None else None,
                orig_text=prev[1] if prev is not None else None,
                cached_before=pre_cached_all.get(uri),
            )
        )

    shadow_target_rels = {t.rel for t in targets}
    shadow_target_uris = {t.uri for t in targets}
    opened_shadow_targets: list[_ShadowTarget] = []
    shadow_opened_caller_uris: list[str] = []
    file_results: dict[str, dict] = {}
    caller_rows: list[dict] = []

    orig_timeout = client.timeout
    deadline = time.monotonic() + budget
    has_caller_work = bool((parsed_caller_positions or raw_extra_callers) and max_caller_files > 0)

    try:
        # Push shadow content for ALL files together (zero disk writes, zero didSave/didChangeWatchedFiles).
        for target in targets:
            if client._dead.is_set():
                raise LspError('LSP server exited during shadow overlay')
            opened_shadow_targets.append(target)
            client.open_text(
                target.path,
                target.shadow_text,
                language=target.language,
                wait_settle=False,
                evict=False,
                record_snapshots=False,
            )

        # Collect version-checked diagnostics for every shadowed file within deadline.
        remaining_files = len(targets)
        for target in targets:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                after_report = {'items': [], 'fresh': False, 'reason': 'shadow diagnostic timeout'}
            else:
                reserve = 0.35 if has_caller_work else 0.0
                avail = max(0.05, remaining * (1.0 - reserve))
                per_file_timeout = max(0.05, avail / remaining_files)
                after_report = client.diagnostic_report(target.uri, timeout=per_file_timeout)
            remaining_files -= 1
            file_results[target.rel] = {
                'before': target.cached_before,
                'after': after_report,
            }

        # Collect 1-hop caller diagnostics while the shadow overlay is active.
        if has_caller_work:
            caller_sites: dict[str, set[int]] = {}
            for pos_uri, pos_path, pos_lang, pos_line, pos_col in parsed_caller_positions:
                remaining = deadline - time.monotonic()
                if remaining <= 0.02:
                    break
                if pos_uri not in client.documents:
                    try:
                        pos_text = pos_path.read_bytes().decode('utf-8')
                    except (OSError, UnicodeDecodeError):
                        continue
                    if pos_uri not in pre_existing_open_uris and pos_uri not in shadow_opened_caller_uris:
                        shadow_opened_caller_uris.append(pos_uri)
                    client.open_text(
                        pos_path,
                        pos_text,
                        language=pos_lang,
                        wait_settle=False,
                        evict=False,
                        record_snapshots=False,
                    )
                client.timeout = max(0.05, remaining)
                locs = client.references(pos_uri, pos_line, pos_col, include_declaration=False)
                for loc in locs:
                    loc_uri = loc['uri']
                    if _uri_is_symlink(loc_uri):
                        continue
                    other_rel = _rel_of(loc_uri, client.root)
                    if other_rel is None or other_rel in shadow_target_rels:
                        continue
                    try:
                        other_path = ws.confine(other_rel, must_exist=True)
                    except WorkspaceError:
                        continue
                    other_real = ws.relativize(other_path)
                    if other_real in shadow_target_rels or other_real != other_rel:
                        continue
                    if other_real not in caller_sites:
                        if len(caller_sites) >= max_caller_files:
                            continue
                        if (
                            _is_excluded(ws, other_rel, other_real)
                            or other_path.is_symlink()
                            or not other_path.is_file()
                            or other_path.stat().st_size > _SHADOW_MAX_FILE_BYTES
                        ):
                            continue
                        caller_sites[other_real] = set()
                    caller_sites[other_real].add(int(loc['line']))

            if raw_extra_callers:
                for entry in raw_extra_callers[:32]:
                    if isinstance(entry, str):
                        cand_raw = entry
                        cand_sites: list[int] = []
                    elif isinstance(entry, dict) and isinstance(entry.get('path'), str):
                        cand_raw = entry['path']
                        raw_sites = entry.get('sites') or []
                        cand_sites = (
                            [s for s in raw_sites[:8] if type(s) is int and s > 0]
                            if isinstance(raw_sites, list)
                            else []
                        )
                    else:
                        continue
                    safe_rel = safe_workspace_rel(client.root, cand_raw, ws=ws)
                    if safe_rel is None or safe_rel in shadow_target_rels:
                        continue
                    if (client.root / safe_rel).is_symlink():
                        continue
                    try:
                        other_path = ws.confine(safe_rel, must_exist=True)
                    except WorkspaceError:
                        continue
                    other_real = ws.relativize(other_path)
                    if other_real in shadow_target_rels or other_real != safe_rel:
                        continue
                    if other_real not in caller_sites:
                        if len(caller_sites) >= max_caller_files:
                            continue
                        if (
                            _is_excluded(ws, safe_rel, other_real)
                            or other_path.is_symlink()
                            or not other_path.is_file()
                            or other_path.stat().st_size > _SHADOW_MAX_FILE_BYTES
                        ):
                            continue
                        caller_sites[other_real] = set()
                    caller_sites[other_real].update(cand_sites)

            for other_rel in sorted(caller_sites):
                remaining = deadline - time.monotonic()
                if remaining <= 0.02:
                    break
                other_path = ws.confine(other_rel, must_exist=True)
                other_uri = other_path.as_uri()
                try:
                    other_bytes = other_path.read_bytes()
                    other_text = other_bytes.decode('utf-8')
                except (OSError, UnicodeDecodeError):
                    continue
                before_report = pre_cached_all.get(other_uri)
                if before_report is not None:
                    disk_digest = hashlib.sha256(other_bytes).hexdigest()
                    if before_report.get('digest') != disk_digest:
                        before_report = None
                other_lang = language_for(other_rel) or ''
                was_caller_open = other_uri in pre_existing_open_uris
                if not was_caller_open and other_uri not in shadow_opened_caller_uris:
                    shadow_opened_caller_uris.append(other_uri)
                client.open_text(
                    other_path,
                    other_text,
                    language=other_lang,
                    wait_settle=False,
                    evict=False,
                    force_reopen=was_caller_open,
                    record_snapshots=False,
                )
                after_report = client.diagnostic_report(
                    other_uri,
                    timeout=max(0.05, deadline - time.monotonic()),
                )
                caller_rows.append({
                    'path': other_rel,
                    'sites': sorted(caller_sites[other_rel]),
                    'before': before_report,
                    'after': after_report,
                })
    finally:
        client.timeout = orig_timeout
        restore_error: Exception | None = None
        restored_open: list[str] = []
        try:
            # 1. Close every caller URI opened solely during shadow.
            for caller_uri in reversed(shadow_opened_caller_uris):
                try:
                    client.close_uri(caller_uri)
                except Exception as exc:
                    if restore_error is None:
                        restore_error = exc

            # 2. Close shadow-only targets first so restored pre-existing docs
            #    revert against clean disk state rather than other shadows.
            for target in reversed(opened_shadow_targets):
                if target.was_open:
                    continue
                try:
                    if target.uri in client.documents:
                        client.close_uri(target.uri)
                except Exception as exc:
                    if restore_error is None:
                        restore_error = exc

            # 3. Restore previously-open shadowed targets with monotone versions.
            was_open_targets = [t for t in opened_shadow_targets if t.was_open]
            for target in was_open_targets:
                try:
                    assert target.orig_text is not None
                    current_doc = client.documents.get(target.uri)
                    if current_doc == (target.orig_version, target.orig_text):
                        restored_open.append(target.uri)
                        continue
                    client.open_text(
                        target.path,
                        target.orig_text,
                        language=target.language,
                        wait_settle=False,
                        evict=False,
                        record_snapshots=False,
                    )
                    restored_open.append(target.uri)
                except Exception as exc:
                    if restore_error is None:
                        restore_error = exc

            # 4. Clear diagnostics for restored & pre-existing open URIs, taint
            #    restored versions so subsequent diagnostics/actions force a
            #    fresh reopen instead of stalling after a popped fast-LSP
            #    restore publish, guard against late cross-file shadow
            #    publishDiagnostics, and scrub _pre_change_caller_diagnostics.
            with client._state_lock:
                for r_uri in restored_open:
                    client.diagnostics.pop(r_uri, None)
                    client._diagnosed.discard(r_uri)
                    doc = client.documents.get(r_uri)
                    if doc is not None:
                        prev_taint = client._tainted_versions.get(r_uri, 0)
                        client._tainted_versions[r_uri] = max(doc[0], prev_taint)
                for other_uri in pre_existing_open_uris:
                    if other_uri in shadow_target_uris:
                        continue
                    client.diagnostics.pop(other_uri, None)
                    client._diagnosed.discard(other_uri)
                    doc = client.documents.get(other_uri)
                    if doc is not None:
                        prev_taint = client._tainted_versions.get(other_uri, 0)
                        client._tainted_versions[other_uri] = max(doc[0], prev_taint)
                for s_uri in shadow_target_uris:
                    client._pre_change_caller_diagnostics.pop(s_uri, None)
                    for saved in client._pre_change_caller_diagnostics.values():
                        saved.pop(s_uri, None)
        except Exception as exc:
            if restore_error is None:
                restore_error = exc

        if client._proc is not None and client._proc.poll() is not None:
            client._dead.set()
        if restore_error is not None or client._dead.is_set():
            raise LspError('shadow overlay restore failed') from restore_error

    return {
        'answer': {'files': file_results, 'callers': caller_rows},
        'server': Path(client.argv[0]).name,
        'pid': client._proc.pid if client._proc is not None else None,
        'versions': {u: v for u, (v, _) in client.documents.items()},
    }


def dispatch(client: Client, request: dict) -> dict:
    from ctx.skeleton import language_for
    from ctx.workspace import WorkspaceError

    operation = request['operation']
    if operation not in _SUPPORTED_OPERATIONS:
        raise LspError('unsupported LSP operation')
    if operation == 'shadow_diagnostics':
        return _dispatch_shadow_diagnostics(client, request)
    rel = request['rel']
    ws, resolved, rel_real = _validate_target(client.root, rel)

    if operation == 'cached_diagnostics':
        uri = resolved.as_uri()
        report = client.cached_diagnostic_report(uri) if uri in client.documents else None
        answer = report if report is not None else {'items': [], 'cached': False}
        return {
            'answer': answer,
            'server': Path(client.argv[0]).name,
            'pid': client._proc.pid if client._proc is not None else None,
            'versions': {u: v for u, (v, _) in client.documents.items()},
        }

    # Snapshot warm diagnostics before any refresh so multi-file didChange
    # refreshes and subsequent caller_diagnostics calls see clean pre-edit
    # baselines rather than cross-file diagnostics pushed during didChange.
    pre_refresh_cached = {
        u: client.cached_diagnostic_report(u) for u in list(client.documents)
    }
    target_uri = resolved.as_uri()
    prior_pre_change: dict[str, dict] = {}
    cached_before: dict[str, dict | None] = {}
    if operation == 'caller_diagnostics':
        prior_pre_change = client.pop_pre_change_caller_diagnostics(target_uri)
        cached_before = pre_refresh_cached

    # Refresh documents already known to this server before answering a new query.
    journal_changed = request.get('_journal_changed_paths')
    target_uris: set[str] = set()
    if isinstance(journal_changed, list):
        for raw in journal_changed:
            if not isinstance(raw, str) or not raw:
                continue
            try:
                target_uris.add(ws.confine(raw, must_exist=False).as_uri())
            except WorkspaceError:
                continue
        refresh_uris = [u for u in list(client.documents) if u in target_uris]
    else:
        changed_paths = _valid_changed_paths(request.get('changed_paths'))
        if changed_paths is not None:
            for raw in changed_paths:
                try:
                    target_uris.add(ws.confine(raw, must_exist=False).as_uri())
                except WorkspaceError:
                    continue
            refresh_uris = [u for u in list(client.documents) if u in target_uris]
        else:
            refresh_uris = list(client.documents)

    for open_uri in refresh_uris:
        opened = _rel_of(open_uri, client.root)
        if opened and not _is_excluded(ws, opened) and (client.root / opened).is_file():
            client.open(opened, language_for(opened) or '', pre_snapshot=pre_refresh_cached)
        else:
            client.close_uri(open_uri)

    trust_target = (
        isinstance(journal_changed, list)
        and resolved.as_uri() not in target_uris
    )
    uri = client.open(
        rel,
        language_for(rel) or '',
        wait_settle=(operation != 'explore_symbol'),
        pre_snapshot=pre_refresh_cached,
        trust_stats=trust_target,
    )
    if operation in {"diagnostics", "actions"}:
        tainted_ver = client._tainted_versions.get(uri)
        if tainted_ver is not None and client.documents.get(uri, (0, ''))[0] <= tainted_ver:
            uri = client.open(rel, language_for(rel) or '', wait_settle=False, force_reopen=True)
    if operation == 'caller_diagnostics':
        # Discard any snapshot created by this caller_diagnostics refresh itself;
        # cached_before already holds the pre-refresh baseline for this call.
        client.pop_pre_change_caller_diagnostics(uri)
    line, col = request.get('line', 1), request.get('col', 1)
    if type(line) is not int or type(col) is not int or line < 1 or col < 1:
        raise LspError('LSP positions must be positive integers')
    if operation == 'definition':
        answer = _sites(client.definition(uri, line, col), client.root)
    elif operation == 'references':
        answer = _sites(client.references(uri, line, col), client.root)
    elif operation == 'hover':
        answer = client.hover(uri, line, col)
    elif operation == 'diagnostics':
        answer = client.diagnostic_report(uri)
    elif operation == 'explore_symbol':
        from ctx.textutil import clip_redacting

        max_refs = request.get('max_refs', 6)
        if type(max_refs) is not int or not 1 <= max_refs <= 20:
            raise LspError('explore_symbol max_refs must be an integer between 1 and 20')
        include_diag = bool(request.get('include_diagnostics', False))

        def _filter_locs(raw_locs: list[dict]) -> list[tuple[str, int, str]]:
            safe_locs: list[dict] = []
            for loc in raw_locs:
                loc_uri = loc.get('uri')
                if not isinstance(loc_uri, str) or _uri_is_symlink(loc_uri):
                    continue
                other_rel = _rel_of(loc_uri, client.root)
                if other_rel is None:
                    continue
                try:
                    other_path = ws.confine(other_rel, must_exist=True)
                except WorkspaceError:
                    continue
                other_real = ws.relativize(other_path)
                if other_path.is_symlink() or _is_excluded(ws, other_rel, other_real):
                    continue
                safe_locs.append(loc)
            rows = _sites(safe_locs, client.root)
            return [row for row in rows if not _is_excluded(ws, row[0])]

        orig_timeout = client.timeout
        req_deadline = request.get('_deadline')
        if isinstance(req_deadline, (int, float)) and not isinstance(req_deadline, bool):
            deadline = min(float(req_deadline), time.monotonic() + 2.0)
        else:
            deadline = time.monotonic() + min(orig_timeout, 2.0)
        definitions: list[tuple[str, int, str]] = []
        hover_text: str | None = None
        refs: list[tuple[str, int, str]] = []
        total_refs = 0
        ref_files = 0
        partial = False
        try:
            rem = deadline - time.monotonic()
            if rem > 0.015:
                client.timeout = rem
                try:
                    raw_defs = client.definition(uri, line, col)
                    definitions = _filter_locs(raw_defs)[:3]
                except LspError:
                    if client._dead.is_set():
                        raise
                    partial = True
            else:
                partial = True

            rem = deadline - time.monotonic()
            if rem > 0.015:
                client.timeout = rem
                try:
                    raw_hover = client.hover(uri, line, col)
                    if isinstance(raw_hover, str):
                        hover_text = clip_redacting(raw_hover, 600)
                except LspError:
                    if client._dead.is_set():
                        raise
                    partial = True
            else:
                partial = True

            rem = deadline - time.monotonic()
            if rem > 0.015:
                client.timeout = rem
                try:
                    raw_refs = client.references(uri, line, col, include_declaration=False)
                    filtered_refs = _filter_locs(raw_refs)
                    total_refs = len(filtered_refs)
                    ref_files = len({r[0] for r in filtered_refs})
                    refs = filtered_refs[:max_refs]
                except LspError:
                    if client._dead.is_set():
                        raise
                    partial = True
            else:
                partial = True

            cached_diag = client.cached_diagnostic_report(uri) if include_diag else None
        finally:
            client.timeout = orig_timeout
        answer = {
            'definitions': definitions,
            'hover': hover_text,
            'refs': refs,
            'total_refs': total_refs,
            'ref_files': ref_files,
            'cached_diagnostics': cached_diag,
            'partial': partial,
        }
    elif operation == 'caller_diagnostics':
        from ctx.read_delta import safe_workspace_rel

        raw_positions = request.get('positions')
        if raw_positions is None:
            positions = [[line, col]]
        else:
            if not isinstance(raw_positions, list):
                raise LspError('caller_diagnostics positions must be a list of [line, col] pairs')
            positions = []
            for pair in raw_positions[:8]:
                if (
                    not isinstance(pair, (list, tuple))
                    or len(pair) != 2
                    or type(pair[0]) is not int
                    or type(pair[1]) is not int
                    or pair[0] < 1
                    or pair[1] < 1
                ):
                    raise LspError('caller_diagnostics positions must be positive [line, col] integers')
                positions.append([pair[0], pair[1]])
        max_files = request.get('max_files', 8)
        if type(max_files) is not int or not 1 <= max_files <= 32:
            raise LspError('caller_diagnostics max_files must be an integer between 1 and 32')

        raw_extra = request.get('extra_callers')
        if raw_extra is not None and not isinstance(raw_extra, list):
            raise LspError('caller_diagnostics extra_callers must be a list')

        orig_timeout = client.timeout
        deadline = time.monotonic() + min(orig_timeout, 2.0)
        caller_sites: dict[str, set[int]] = {}
        callers: list[dict] = []
        try:
            for pos_line, pos_col in positions:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                client.timeout = max(0.05, remaining)
                locs = client.references(uri, pos_line, pos_col, include_declaration=False)
                for loc in locs:
                    loc_uri = loc['uri']
                    if _uri_is_symlink(loc_uri):
                        continue
                    other_rel = _rel_of(loc_uri, client.root)
                    if other_rel is None or other_rel == rel_real:
                        continue
                    if other_rel not in caller_sites:
                        if len(caller_sites) >= max_files:
                            continue
                        try:
                            other_path = ws.confine(other_rel, must_exist=True)
                        except WorkspaceError:
                            continue
                        other_real = ws.relativize(other_path)
                        if (
                            _is_excluded(ws, other_rel, other_real)
                            or other_path.is_symlink()
                            or not other_path.is_file()
                            or other_path.stat().st_size > 2 * 1024 * 1024
                        ):
                            continue
                        caller_sites[other_rel] = set()
                    caller_sites[other_rel].add(int(loc['line']))

            if raw_extra:
                for entry in raw_extra[:32]:
                    if isinstance(entry, str):
                        cand_raw = entry
                        cand_sites: list[int] = []
                    elif isinstance(entry, dict) and isinstance(entry.get('path'), str):
                        cand_raw = entry['path']
                        raw_sites = entry.get('sites') or []
                        cand_sites = (
                            [s for s in raw_sites[:8] if type(s) is int and s > 0]
                            if isinstance(raw_sites, list)
                            else []
                        )
                    else:
                        continue
                    safe_rel = safe_workspace_rel(client.root, cand_raw, ws=ws)
                    if safe_rel is None:
                        continue
                    cand_link = client.root / safe_rel
                    if cand_link.is_symlink():
                        continue
                    try:
                        other_path = ws.confine(safe_rel, must_exist=True)
                    except WorkspaceError:
                        continue
                    other_real = ws.relativize(other_path)
                    if other_real == rel_real or other_real != safe_rel:
                        continue
                    if other_real not in caller_sites:
                        if len(caller_sites) >= max_files:
                            continue
                        if (
                            _is_excluded(ws, safe_rel, other_real)
                            or other_path.is_symlink()
                            or not other_path.is_file()
                            or other_path.stat().st_size > 2 * 1024 * 1024
                        ):
                            continue
                        caller_sites[other_real] = set()
                    caller_sites[other_real].update(cand_sites)

            staged_callers: list[tuple[str, str, dict | None]] = []
            for other_rel in sorted(caller_sites):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                client.timeout = max(0.05, remaining)
                other_path = ws.confine(other_rel, must_exist=True)
                other_uri = other_path.as_uri()
                before_report = prior_pre_change.get(other_uri)
                if before_report is not None:
                    try:
                        disk_digest = hashlib.sha256(other_path.read_bytes()).hexdigest()
                    except OSError:
                        disk_digest = None
                    if disk_digest is None or before_report.get('digest') != disk_digest:
                        before_report = None
                if before_report is None:
                    before_report = cached_before.get(other_uri)
                lang = language_for(other_rel) or ''
                if other_uri in client.documents:
                    client.open(other_rel, lang, wait_settle=False, force_reopen=True)
                else:
                    client.open(other_rel, lang, wait_settle=False)
                staged_callers.append((other_rel, other_uri, before_report))

            for other_rel, other_uri, before_report in staged_callers:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                client.timeout = max(0.05, remaining)
                after_report = client.diagnostic_report(other_uri, timeout=max(0.05, remaining))
                callers.append({
                    'path': other_rel,
                    'sites': sorted(caller_sites[other_rel]),
                    'before': before_report,
                    'after': after_report,
                })
        finally:
            client.timeout = orig_timeout
        answer = {'callers': callers}
    elif operation == 'rename':
        if not client.capabilities.get('renameProvider'):
            raise LspError('server does not advertise rename support')
        name = request.get('new_name')
        if not isinstance(name, str) or not name or len(name) > 256 or any(c.isspace() for c in name):
            raise LspError('rename requires a nonempty name without whitespace, at most 256 characters')
        params = _pos(uri, line, col)
        params['newName'] = name
        answer = client.request('textDocument/rename', params)
        # Some servers (gopls) attach version 0 to unopened files. Establish
        # actual client versions and ask again, never treat 0 as a wildcard.
        documents = answer.get('documentChanges', []) if isinstance(answer, dict) else []
        unopened = set()
        for item in documents if isinstance(documents, list) else []:
            document = item.get('textDocument', {}) if isinstance(item, dict) else {}
            target = document.get('uri')
            if isinstance(target, str) and document.get('version') is not None and target not in client.documents:
                unopened.add(target)
        if unopened:
            if len(client.documents) + len(unopened) > 64:
                raise LspError('rename needs more than 64 open documents; narrow the workspace')
            for target in sorted(unopened):
                if _uri_is_symlink(target):
                    raise LspError('rename target is a symlink')
                target_rel = _rel_of(target, client.root)
                if target_rel is None or _is_excluded(ws, target_rel):
                    raise LspError('rename target is outside or excluded from the workspace')
                path = ws.confine(target_rel, must_exist=True)
                target_real = ws.relativize(path)
                if _is_excluded(ws, target_rel, target_real):
                    raise LspError('rename target is outside or excluded from the workspace')
                if path.is_symlink():
                    raise LspError('rename target is a symlink')
                client.open(target_rel, language_for(target_rel) or '')
            answer = client.request('textDocument/rename', params)
    else:
        if not client.capabilities.get('codeActionProvider'):
            raise LspError('server does not advertise code actions')
        position = _pos(uri, line, col)['position']
        diagnostic = client.diagnostics.get(uri, {})
        current = diagnostic.get('version') == client.documents[uri][0]
        answer = client.request('textDocument/codeAction', {
            'textDocument': {'uri': uri}, 'range': {'start': position, 'end': position},
            'context': {'diagnostics': diagnostic.get('diagnostics', []) if current else []}})
    return {'answer': answer, 'server': Path(client.argv[0]).name,
            'pid': client._proc.pid if client._proc is not None else None,
            'versions': {u: v for u, (v, _) in client.documents.items()}}


def _refresh_project(
    client: Client,
    previous: dict | None,
    *,
    journal: ChangeJournal | None = None,
) -> dict:
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(str(client.root))
    files = ws.list_files()
    if len(files) > 20000:
        raise LspError('workspace exceeds the 20000-file persistent LSP watch limit')
    current = {}
    watched_dirs: set[Path] = {ws.root.resolve()} if journal is not None else set()
    for name in files:
        path = ws.confine(name, must_exist=True)
        if _is_excluded(ws, name, ws.relativize(path)):
            continue
        stat = path.stat()
        current[path.as_uri()] = (stat.st_mtime_ns, stat.st_size)
        if journal is not None:
            watched_dirs.add(path.parent)
    if previous is not None:
        events = [{'uri': uri, 'type': 1 if uri not in previous else 2}
                  for uri, value in current.items() if previous.get(uri) != value]
        events.extend({'uri': uri, 'type': 3} for uri in previous.keys() - current.keys())
        if events:
            client.diagnostics.clear()
            client._diagnosed.clear()
            client.notify('workspace/didChangeWatchedFiles', {'changes': events})
    if journal is not None:
        journal.seed_and_reset(watched_dirs)
    return current


def _refresh_project_targeted(client: Client, previous: dict, changed_paths: list[str]) -> dict:
    from ctx.workspace import WorkspaceError, resolve_workspace

    ws = resolve_workspace(str(client.root))
    current = dict(previous)
    events: list[dict] = []
    changed_uris: set[str] = set()
    seen_uris: set[str] = set()
    for raw in changed_paths:
        if not isinstance(raw, str) or not raw:
            continue
        try:
            path = ws.confine(raw, must_exist=False)
        except WorkspaceError:
            continue
        rel_asked = ws.relativize_as_asked(raw)
        rel_real = ws.relativize(path)
        if _is_excluded(ws, rel_asked, rel_real):
            continue
        uri = path.as_uri()
        if uri in seen_uris:
            continue
        seen_uris.add(uri)
        if path.is_file():
            stat = path.stat()
            value = (stat.st_mtime_ns, stat.st_size)
            if uri not in current:
                events.append({'uri': uri, 'type': 1})
                changed_uris.add(uri)
            elif current[uri] != value:
                events.append({'uri': uri, 'type': 2})
                changed_uris.add(uri)
            elif uri in client.documents:
                try:
                    if path.read_bytes() != client.documents[uri][1].encode('utf-8'):
                        events.append({'uri': uri, 'type': 2})
                        changed_uris.add(uri)
                except OSError:
                    pass
            current[uri] = value
        elif uri in current:
            events.append({'uri': uri, 'type': 3})
            changed_uris.add(uri)
            del current[uri]
    if events:
        for uri in changed_uris:
            prev_diag = client.diagnostics.pop(uri, None)
            if prev_diag is not None:
                client._previous_diagnostics[uri] = prev_diag
            client._diagnosed.discard(uri)
        client.notify('workspace/didChangeWatchedFiles', {'changes': events})
    return current


def _subprocess_env() -> dict[str, str]:
    """Build subprocess env keeping ``ctx`` importable under ``python -P``."""
    import ctx as _ctx_pkg

    env = dict(os.environ)
    pkg_parent = str(Path(_ctx_pkg.__file__).resolve().parent.parent)
    existing = env.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    if pkg_parent not in parts:
        env["PYTHONPATH"] = os.pathsep.join([pkg_parent, *parts]) if parts else pkg_parent
    return env


def _probe_socket(address: Path) -> bool:
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(0.05)
    try:
        sock.connect(str(address))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _pid_alive(pid_file: Path) -> bool:
    try:
        st = pid_file.stat()
        if time.time() - st.st_mtime > 30:
            return False
        pid = int(pid_file.read_text(encoding='utf-8').strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        stat_txt = Path(f"/proc/{pid}/stat").read_text(encoding='utf-8')
        rparen = stat_txt.rfind(")")
        if rparen != -1 and stat_txt[rparen + 2 : rparen + 3] == "Z":
            return False
    except OSError:
        pass
    return True


def _reap_proc(proc: subprocess.Popen) -> None:
    try:
        proc.wait()
    except OSError:
        pass


def ensure_warm_background(
    root: Path, argv: list[str], *, seed_rel: str | None = None
) -> bool:
    """Non-blocking warm-up: return True if broker is warm or warming, False otherwise."""
    if os.name != 'posix' or os.environ.get('CTX_LSP_REUSE', '').lower() in {'off', '0', 'false'}:
        return False
    import fcntl

    try:
        address = _address(root, argv)
    except (LspError, OSError):
        return False
    if _probe_socket(address):
        return True
    try:
        with address.with_suffix('.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            if _probe_socket(address):
                return True
            pid_file = address.with_suffix('.warm.pid')
            if _pid_alive(pid_file):
                return True
            address.unlink(missing_ok=True)
            cmd = [
                sys.executable, '-P', '-m', 'ctx.lsp_service',
                str(address), str(root.resolve()), json.dumps(argv), '--eager',
            ]
            if isinstance(seed_rel, str) and seed_rel:
                cmd.extend(['--seed', seed_rel])
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
                env=_subprocess_env(),
            )
            threading.Thread(target=_reap_proc, args=(proc,), daemon=True).start()
            try:
                pid_file.write_text(str(proc.pid), encoding='utf-8')
            except OSError:
                pass
            return True
    except OSError:
        return False


def request_if_warm(
    root: Path,
    argv: list[str],
    payload: dict,
    timeout: float,
    *,
    warm_background: bool = False,
) -> dict | None:
    """Send a request only if a warm broker is already listening; never cold-spawn."""
    if os.name != 'posix' or os.environ.get('CTX_LSP_REUSE', '').lower() in {'off', '0', 'false'}:
        return None
    deadline = time.monotonic() + timeout
    address = _address(root, argv)
    sock = socket.socket(socket.AF_UNIX)
    sock.settimeout(max(.01, deadline - time.monotonic()))
    try:
        sock.connect(str(address))
    except (FileNotFoundError, ConnectionRefusedError):
        sock.close()
        if warm_background:
            raw_rel = payload.get('rel')
            ensure_warm_background(
                root, argv, seed_rel=raw_rel if isinstance(raw_rel, str) and raw_rel else None
            )
        return None
    except BaseException:
        sock.close()
        raise
    with sock:
        sock.settimeout(max(.01, deadline - time.monotonic()))
        _send(sock, {**payload, 'timeout': timeout})
        result = _receive(sock)
    if 'error' in result:
        raise LspError(result['error'])
    return result


def request(root: Path, argv: list[str], payload: dict, timeout: float) -> dict:
    import fcntl

    deadline = time.monotonic() + timeout
    address = _address(root, argv)
    def connect():
        sock = socket.socket(socket.AF_UNIX)
        sock.settimeout(max(.01, deadline - time.monotonic()))
        try:
            sock.connect(str(address))
        except BaseException:
            sock.close()
            raise
        return sock

    with address.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            sock = connect()
        except (FileNotFoundError, ConnectionRefusedError):
            address.unlink(missing_ok=True)
            proc = subprocess.Popen([sys.executable, '-P', '-m', 'ctx.lsp_service', str(address),
                                     str(root.resolve()), json.dumps(argv)],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True,
                                    env=_subprocess_env())
            startup_deadline = min(deadline, time.monotonic() + 5)
            while True:
                try:
                    sock = connect()
                    threading.Thread(target=_reap_proc, args=(proc,), daemon=True).start()
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    if proc.poll() is not None or time.monotonic() >= startup_deadline:
                        if proc.poll() is None:
                            try:
                                proc.terminate()
                                proc.wait(timeout=2.0)
                            except subprocess.TimeoutExpired:
                                try:
                                    proc.kill()
                                except OSError:
                                    pass
                                try:
                                    proc.wait(timeout=2.0)
                                except subprocess.TimeoutExpired:
                                    pass
                            except OSError:
                                pass
                        else:
                            try:
                                proc.wait(timeout=0)
                            except (OSError, subprocess.TimeoutExpired):
                                pass
                        raise LspError('LSP broker failed to start') from None
                    time.sleep(.02)
    with sock:
        sock.settimeout(max(.01, deadline - time.monotonic()))
        _send(sock, {**payload, 'timeout': timeout})
        result = _receive(sock)
    if 'error' in result:
        raise LspError(result['error'])
    return result


def serve(
    address: Path,
    root: Path,
    argv: list[str],
    *,
    eager: bool = False,
    seed_rel: str | None = None,
) -> None:
    client = None
    project = None
    bound = False
    journal = ChangeJournal(root)
    pid_file = address.with_suffix('.warm.pid')
    idle = min(600, max(.2, float(os.environ.get('CTX_LSP_IDLE_S', '120'))))
    try:
        if eager:
            try:
                client = Client(argv, root, timeout=DEFAULT_TIMEOUT_S).__enter__()
                project = _refresh_project(client, None, journal=journal)
                if isinstance(seed_rel, str) and seed_rel:
                    from ctx.skeleton import language_for

                    try:
                        _validate_target(root, seed_rel)
                        client.timeout = min(DEFAULT_TIMEOUT_S, 2.5)
                        client.open(seed_rel, language_for(seed_rel) or '', wait_settle=True)
                    except (LspError, OSError, ValueError):
                        pass
                    finally:
                        client.timeout = DEFAULT_TIMEOUT_S
            except (LspError, OSError, ValueError):
                return
        with socket.socket(socket.AF_UNIX) as listener:
            try:
                listener.bind(str(address))
            except OSError:
                return
            bound = True
            address.chmod(0o600)
            if eager:
                pid_file.unlink(missing_ok=True)
            listener.listen(8)
            listener.settimeout(.2)
            last = time.monotonic()
            while time.monotonic() - last < idle:
                try:
                    sock, _ = listener.accept()
                except socket.timeout:
                    continue
                with sock:
                    sock.settimeout(5)
                    try:
                        payload = _receive_or_eof(sock)
                    except OSError:
                        continue
                    if payload is None:
                        continue
                    req_start = time.monotonic()
                    operation = None
                    try:
                        timeout = float(payload['timeout'])
                        if not 0 < timeout <= 120:
                            raise LspError('timeout must be greater than 0 and at most 120 seconds')
                        operation = payload.get('operation')
                        if operation == 'explore_symbol':
                            payload = dict(payload)
                            payload['_deadline'] = req_start + max(0.05, timeout - 0.03)
                        if operation == 'cached_diagnostics' and client is None:
                            _validate_target(root, payload['rel'])
                            result = {
                                'answer': {'items': [], 'cached': False},
                                'server': Path(argv[0]).name,
                                'pid': None,
                                'versions': {},
                            }
                        else:
                            if client is None:
                                client = Client(argv, root, timeout=timeout).__enter__()
                                project = None
                            client.timeout = timeout
                            if operation not in {'cached_diagnostics', 'shadow_diagnostics'}:
                                explicit_changed = _valid_changed_paths(payload.get('changed_paths'))
                                effective_changed: list[str] | None = None
                                if project is None:
                                    project = _refresh_project(client, None, journal=journal)
                                else:
                                    dirty, needs_full = journal.drain()
                                    if explicit_changed is not None:
                                        merged = (
                                            list(dict.fromkeys([*explicit_changed, *sorted(dirty)]))
                                            if journal.watching and dirty
                                            else explicit_changed
                                        )
                                        if merged:
                                            project = _refresh_project_targeted(client, project, merged)
                                        effective_changed = merged
                                        if needs_full:
                                            journal.needs_full_refresh = True
                                    elif not needs_full and journal.watching:
                                        if dirty:
                                            merged = sorted(dirty)
                                            project = _refresh_project_targeted(client, project, merged)
                                            effective_changed = merged
                                        else:
                                            effective_changed = []
                                    else:
                                        project = _refresh_project(client, project, journal=journal)
                                if effective_changed is not None:
                                    payload = dict(payload)
                                    payload['_journal_changed_paths'] = effective_changed
                            result = dispatch(client, payload)
                    except (LspError, OSError, ValueError, KeyError, TypeError) as exc:
                        keep_warm = (
                            isinstance(exc, LspError)
                            and 'timed out' in str(exc)
                            and client is not None
                            and not client._dead.is_set()
                            and operation != 'shadow_diagnostics'
                        )
                        if client is not None and not keep_warm:
                            client.close()
                            client = None
                            project = None
                        try:
                            _send(sock, {'error': str(exc)})
                        except OSError:
                            pass
                    else:
                        try:
                            _send(sock, result)
                        except OSError:
                            pass
                last = time.monotonic()
    finally:
        journal.close()
        if client is not None:
            client.__exit__()
        if bound:
            address.unlink(missing_ok=True)
        if eager:
            try:
                if pid_file.exists() and pid_file.read_text(encoding='utf-8').strip() == str(os.getpid()):
                    pid_file.unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == '__main__':
    extra = sys.argv[4:]
    seed_arg: str | None = None
    if '--seed' in extra:
        s_idx = extra.index('--seed')
        if s_idx + 1 < len(extra):
            seed_arg = extra[s_idx + 1]
    serve(
        Path(sys.argv[1]),
        Path(sys.argv[2]),
        json.loads(sys.argv[3]),
        eager='--eager' in extra,
        seed_rel=seed_arg,
    )
