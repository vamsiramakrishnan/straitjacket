"""Search targets: the searchable units addressed by ``ctx search`` (run
streams, blobs, and repo files) and how each kind is resolved."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ctx import pathglob
from ctx.refs import Ref
from ctx.sessiondir import LEDGER_DIR_NAME
from ctx.store import Store
from ctx.textutil import short_id
from ctx.workspace import Workspace

from .common import RetrievalError, _peek_blob


def _glob_match(rel: str, glob: str) -> bool:
    """One glob dialect, shared with the ignore matcher (see ctx.pathglob).

    Was raw ``fnmatch``, whose ``*`` crosses ``/``: ``--glob 'src/*.py'``
    reached ``src/sub/nested.py`` here while the same pattern did not on the
    ignore side. ``**/x`` still matches a top-level ``x`` -- gitwildmatch
    gives that natively rather than by special case.
    """
    return pathglob.matches(rel, glob)


def _stream_bytes(store: Store, blob_ref: str) -> bytes:
    """A stored stream's bytes; :class:`RetrievalError` for a binary one."""
    blob_hash = str(blob_ref).removeprefix("sha256:")
    # Bounded memory (task 3): sniff only the first 8 KiB before deciding to
    # load the rest — a huge binary blob must not be fully read into memory
    # just to be rejected. See the perf-pass benchmark in the report.
    if b"\x00" in _peek_blob(store, blob_hash):
        raise RetrievalError("binary stream: use --bytes selectors on blob content")
    return store.get_blob(blob_hash)


def _stream_text(store: Store, blob_ref: str) -> str:
    """A stored stream's text."""
    return _stream_bytes(store, blob_ref).decode("utf-8", "replace")


def _blanked_line(data: bytes, x: int, y: int) -> tuple[str, int, int]:
    """The stored lines holding bytes ``[x, y)``, as stored, and where
    those bytes lie in them (characters): what a search matches to count
    the matches the blanking withheld."""
    ls = data.rfind(b"\n", 0, x) + 1
    le = data.find(b"\n", y)
    le = len(data) if le < 0 else le
    a = len(data[ls:x].decode("utf-8", "replace"))
    return data[ls:le].decode("utf-8", "replace"), a, a + len(data[x:y].decode("utf-8", "replace"))


@dataclass(frozen=True, slots=True)
class SearchTarget:
    """One searchable unit addressed by character offsets.

    All line geometry runs on C-speed primitives (``count``/``find``/
    ``rfind``) computed only where needed — no O(lines) Python loop, no
    line-start index materialization. Matching is ``finditer`` whole-text.
    """

    label: str  # e.g. run:ab12cd34ef56#stdout or repo path
    text: str
    #: A capped run stream's ctx.capture.CapMap: ``text`` is the stored head
    #: and tail, and line numbers are mapped back to the original stream.
    capture: Any = None
    #: Of a capped stream, the bytes beside its cuts that ``text`` has
    #: blanked (``bytes 2041:2048 and 9953:9989``, original offsets), and the
    #: stored lines that hold them as stored, with where they lie in each.
    blanked: str = ""
    blanked_lines: tuple[tuple[str, int, int], ...] = ()

    @property
    def n_lines(self) -> int:
        if not self.text:
            return 0
        return self.text.count("\n") + (0 if self.text.endswith("\n") else 1)

    def line_start_of(self, char_pos: int) -> int:
        """Offset of the start of the line containing char_pos."""
        return self.text.rfind("\n", 0, char_pos) + 1

    def line_no_of(self, line_start: int) -> int:
        """1-indexed line number for a line-start offset (O(offset) memchr)."""
        return self.text.count("\n", 0, line_start) + 1

    def line_text_at(self, line_start: int) -> str:
        end = self.text.find("\n", line_start)
        return self.text[line_start : end if end != -1 else len(self.text)]

    def prev_line_start(self, line_start: int) -> int | None:
        if line_start <= 0:
            return None
        return self.text.rfind("\n", 0, line_start - 1) + 1

    def next_line_start(self, line_start: int) -> int | None:
        end = self.text.find("\n", line_start)
        if end == -1 or end + 1 >= len(self.text):
            return None
        return end + 1


def _resolve_run_targets(
    store: Store, ref: Ref, *, glob: str | None = None, policy: Any = None
) -> tuple[list[SearchTarget], int]:
    """Returns (targets, streams_skipped_binary).

    Debt 135d7df383 (S6 bug-bash): a binary stream used to raise straight out
    of this function, aborting the whole multi-stream search even when the
    OTHER stream (e.g. a text stderr next to a binary stdout) had a perfectly
    searchable match. It is skipped instead, with a declared, counted note —
    the same contract ``_resolve_repo_targets`` already honors for binary
    files.
    """
    manifest = store.get_manifest(ref.id or "")
    short = short_id(manifest["id"])
    names = [ref.stream] if ref.stream else ["stdout", "stderr"]
    targets: list[SearchTarget] = []
    skipped_binary = 0
    for name in names:
        meta = manifest["streams"].get(name)
        if not meta or not meta["bytes"]:
            continue
        from ctx.capture import CapMap, blanked_read

        cm = CapMap.of(meta)
        try:
            data = _stream_bytes(store, meta["blob"])
        except RetrievalError:
            skipped_binary += 1
            continue
        label = f"run:{short}#{name}"
        if glob and not _glob_match(label, glob):  # --glob was documented but never threaded into run: search, making it a silent no-op
            continue
        # A capped stream: the bytes beside its cuts are blanked (under
        # ``policy``, the workspace's redaction section), as every reader of
        # it blanks them, and the search says so.
        stored = data

        def read(a: int, b: int, d: bytes = stored) -> bytes:
            return d[a:b]

        spans = cm.cut_spans(read, policy) if cm is not None else []
        if spans:
            data = blanked_read(read, spans)(0, len(stored))
        targets.append(SearchTarget(
            label=label, text=data.decode("utf-8", "replace"), capture=cm,
            blanked=cm.blanked_text(spans) if cm is not None else "",
            blanked_lines=tuple(_blanked_line(stored, x, y) for x, y in spans)))
    return targets, skipped_binary


#: Files a repo walk reads at most, in path order (``max_files``'s default).
REPO_SCAN_MAX_FILES = 5000


def _resolve_repo_targets(
    store: Store,
    ws: Workspace,
    ref: Ref,
    *,
    glob: str | None,
    scope: str | None,
    max_files: int = REPO_SCAN_MAX_FILES,
    keep=None,
    binary: list[str] | None = None,
    unread: list[str] | None = None,
) -> tuple[list[SearchTarget], int, int]:
    """Returns (targets, files_considered, files_skipped_binary). ``keep``
    is an optional per-path predicate (the query language's path and
    language filters) applied after the glob. ``binary``, when given, also
    receives the path of each file skipped as binary, for a caller that
    must say which files it could not read (refs' member pass: a ``.py``
    file holding a NUL byte is one Python refuses to parse). ``unread``,
    when given, receives the paths past ``max_files``, in path order, for a
    caller that must say what its capped walk did not read."""
    roots: list[str | None]
    if scope:
        scoped = ws.config.scopes.get(scope)
        if not scoped:
            raise RetrievalError(
                f"unknown scope {scope!r}; configured: {sorted(ws.config.scopes) or 'none'}"
            )
        roots = list(scoped)
    else:
        roots = [ref.path]

    rels: list[str] = []
    for root in roots:
        rels.extend(ws.list_files(root))
    rels = sorted(dict.fromkeys(rels))
    # The session ledger is bookkeeping, never evidence (hook.py rule; the
    # q search stage and generation hashing exclude it likewise). It also
    # grows as the harness runs, so including it makes repo search observe
    # its own state — the byte-stability failure mode, engine-independent.
    rels = [
        r for r in rels if r.replace("\\", "/").split("/")[0] != LEDGER_DIR_NAME
    ]
    if glob:
        rels = [r for r in rels if _glob_match(r, glob)]
    if keep is not None:
        rels = [r for r in rels if keep(r)]
    total_before_cap = len(rels)  # considered must reflect pre-cap size, not the capped list
    if unread is not None:
        unread.extend(rels[max_files:])
    rels = rels[:max_files]

    targets: list[SearchTarget] = []
    skipped_binary = 0
    # Named distinctly from the ``root`` loop variable above (str | None,
    # one per configured scope root) — reusing the name there confused
    # mypy's type-flow into a spurious str|None/Path union (part of debt
    # bf48ba3c4e's mypy residual, closed out by this split).
    ws_root = ws.root
    for rel in rels:
        # rels come from ws.list_files (already confined + ignore-filtered);
        # skip per-file re-confinement syscalls on the hot loop.
        try:
            data = (ws_root / rel).read_bytes()
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            skipped_binary += 1
            if binary is not None:
                binary.append(rel)
            continue
        targets.append(SearchTarget(label=rel, text=data.decode("utf-8", "replace")))
    return targets, total_before_cap, skipped_binary
