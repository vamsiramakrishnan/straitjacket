"""One name, and one join, for the house ledger directory (R2).

``.ctx-session-reads/`` is the workspace-local bookkeeping area: the session
read counter, the reflex/intervention ledgers, the emission-governor state,
the Tier-0 proxy's ``proxy/window.json``, the guard's failure ledger and its
fail-closed ``gate-fallback/`` spill area. It is *bookkeeping, never
evidence* — retrieval, generation hashing and the census walk all exclude it
by name, precisely because it grows as the harness runs and including it
would make the harness observe its own state.

It used to be spelled inline at ~30 places under four different local names
(``_LEDGER_DIR``, ``_LEDGER_DIR_NAME``, ``_GENERATION_EXCLUDE_DIR``,
``_SNAPSHOT_EXCLUDE_DIR``) with two different join styles, and several sites
re-derived a *parent* of a subpath rather than asking for the subpath. None
of the copies disagreed — the cost was that any future change had to land in
all of them.

Hot-path discipline: this module is imported by :mod:`ctx.hook`, which runs
in a fresh interpreter on every intercepted tool call and whose import graph
is pinned by ``tests/test_hook_hot_path.py``. It therefore imports ``os``
only. ``pathlib`` is taken lazily inside :func:`session_reads_path`, the
adapter for the (majority) callers that already hold a ``Path``; the join
itself is defined exactly once, in :func:`session_reads_dir`.
"""

from __future__ import annotations

import os

__all__ = ["LEDGER_DIR_NAME", "PRIVATE_LEDGERS", "private_ledger_dir",
           "session_reads_dir", "session_reads_path"]

#: The directory name itself. Use this when the *name* is what matters —
#: excluding a top-level component from a walk, a glob, or a listing.
LEDGER_DIR_NAME = ".ctx-session-reads"


#: Ledgers whose rows carry text taken from commands and tool inputs (run
#: signatures, ``ctx q`` pipelines, permission rules). Under the workspace
#: they made a later recursive content search match its own earlier
#: pattern, in a pipeline too, where nothing can filter it; and they kept
#: anything typed on a command line in a file under the repository. They
#: live in ctx's state directory instead, beside the artifact store, keyed by
#: the workspace, in a directory only the user can read.
PRIVATE_LEDGERS = frozenset({
    "reflex.json", "reflex.json.lock", "reflex-outcomes.jsonl",
    "interventions.jsonl", "interventions.cursor.json", "steering-shadow.jsonl",
    "steering-decisions.jsonl", "q-dry.json", "q-dry.jsonl", "ccperm-cache.json",
    # Holds the workspace's absolute path and the learned command signatures.
    "guard-policy-cache.json",
    "working-set.json",
    "explore-lsp.json",
    "session-shadow.jsonl",   # transcript paths
    "session-carry.json",
})

_PRIVATE_DIRS: dict[str, str] = {}


def private_ledger_dir(workspace_root) -> str:
    """``<state>/ledgers/<workspace key>``: where :data:`PRIVATE_LEDGERS`
    live. ``<state>`` is the artifact store's root (``CTX_STATE_HOME``, else
    ``$XDG_STATE_HOME/ctx``, else ``~/.local/state/ctx``)."""
    base = os.environ.get("CTX_STATE_HOME")
    if not base:
        xdg = os.environ.get("XDG_STATE_HOME")
        base = os.path.join(xdg or os.path.join(os.path.expanduser("~"), ".local", "state"), "ctx")
    key = str(workspace_root)
    digest = _PRIVATE_DIRS.get(key)
    if digest is None:
        import hashlib

        digest = hashlib.sha256(
            os.path.realpath(key).encode("utf-8", "surrogateescape")).hexdigest()[:20]
        _PRIVATE_DIRS[key] = digest
    return os.path.join(base, "ledgers", digest)


def _is_private(name: str) -> bool:
    if name in PRIVATE_LEDGERS:
        return True
    # Atomic-write temp names: `reflex.json.<pid>.<rand>`.
    return name.startswith((
        "reflex.json.",
        "guard-policy-cache.json.",
        "working-set.json.",
        "explore-lsp.json.",
        "session-carry.json.",
    ))


def global_config_path() -> str:
    """User-global ctx config path (``$XDG_CONFIG_HOME/ctx/config.toml`` or
    ``~/.config/ctx/config.toml``)."""
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return os.path.join(xdg, "ctx", "config.toml")
    return os.path.join(os.path.expanduser("~"), ".config", "ctx", "config.toml")


def _read_store_ledgers_setting(path: str) -> str | None:
    """Fast, stdlib-only reader for ``[store] ledgers = "private"|"repo"``."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            in_store = False
            for raw in fh:
                line = raw.split("#", 1)[0].strip()
                if not line:
                    continue
                if line.startswith("[") and line.endswith("]"):
                    in_store = line[1:-1].strip() == "store"
                    continue
                if in_store and "=" in line:
                    key, val = line.split("=", 1)
                    if key.strip() == "ledgers":
                        cleaned = val.strip().strip('"').strip("'").strip().lower()
                        if cleaned in ("private", "repo"):
                            return cleaned
    except OSError:
        return None
    return None


def ledger_mode_reason(workspace_root) -> tuple[bool, str]:
    """Return ``(is_private, human_reason)`` for ``workspace_root``."""
    env_val = os.environ.get("CTX_PRIVATE_LEDGERS_ALL", "").strip().lower()
    if env_val in ("1", "true", "yes", "on"):
        return True, "private (CTX_PRIVATE_LEDGERS_ALL=1 — worktree stays git-clean)"
    if env_val in ("0", "false", "no", "off"):
        return False, "repo-local (CTX_PRIVATE_LEDGERS_ALL=0)"
    raw = os.environ.get("CTX_PRIVATE_LEDGER_PREFIXES", "")
    if raw and workspace_root:
        ws = str(workspace_root)
        ws_real = ""
        for entry in raw.split(os.pathsep):
            prefix = entry.strip()
            if not prefix:
                continue
            norm = prefix.rstrip(os.sep) or os.sep
            sep_prefix = norm if norm.endswith(os.sep) else norm + os.sep
            if ws == norm or ws.startswith(sep_prefix):
                return True, "private (CTX_PRIVATE_LEDGER_PREFIXES — worktree stays git-clean)"
            if not ws_real:
                try:
                    ws_real = os.path.realpath(ws)
                except OSError:
                    ws_real = ws
            if ws_real == norm or ws_real.startswith(sep_prefix):
                return True, "private (CTX_PRIVATE_LEDGER_PREFIXES — worktree stays git-clean)"
    if workspace_root:
        ws_cfg = os.path.join(str(workspace_root), "ctx.toml")
        ws_mode = _read_store_ledgers_setting(ws_cfg)
        if ws_mode == "private":
            return True, "private (ctx.toml [store] ledgers = \"private\" — worktree stays git-clean)"
        if ws_mode == "repo":
            return False, "repo-local (ctx.toml [store] ledgers = \"repo\")"
    g_cfg = global_config_path()
    g_mode = _read_store_ledgers_setting(g_cfg)
    if g_mode == "private":
        return True, f"private ({g_cfg} — worktree stays git-clean)"
    if g_mode == "repo":
        return False, f"repo-local ({g_cfg})"
    return False, "repo-local (set [store] ledgers = \"private\" or run ctx setup --global)"


def _force_private_all(workspace_root) -> bool:
    """True when all ledgers for ``workspace_root`` must stay outside the
    repository (e.g. read-only, shared, or snapshot-retaining filesystems).

    Controlled by:
    - ``CTX_PRIVATE_LEDGERS_ALL`` (``1``/``true``/``yes``/``on`` or ``0``/``false``/``no``/``off``)
    - ``CTX_PRIVATE_LEDGER_PREFIXES`` (``os.pathsep``-separated prefixes)
    - ``[store] ledgers = "private"`` in ``ctx.toml`` or ``~/.config/ctx/config.toml``
    """
    is_private, _ = ledger_mode_reason(workspace_root)
    return is_private


def session_reads_dir(workspace_root, *parts: str) -> str:
    """``<workspace_root>/.ctx-session-reads[/parts...]`` as a plain string.

    The single definition of the join. ``parts`` addresses a file or subtree
    *inside* the ledger directory (``"proxy", "window.json"``,
    ``"gate-fallback"``, ``f"{session_id}.count"``); ask for the subpath
    rather than re-deriving it from a separately-built parent. A file named
    in :data:`PRIVATE_LEDGERS` (or any ledger under a private-ledger
    environment override) resolves to :func:`private_ledger_dir`.
    """
    if _force_private_all(workspace_root):
        return os.path.join(private_ledger_dir(workspace_root), *parts)
    if parts and _is_private(parts[0]):
        private = os.path.join(private_ledger_dir(workspace_root), *parts)
        if len(parts) == 1 and not os.path.lexists(private):
            _adopt_legacy(os.path.join(str(workspace_root), LEDGER_DIR_NAME, parts[0]), private)
        return private
    return os.path.join(str(workspace_root), LEDGER_DIR_NAME, *parts)


def _adopt_legacy(legacy: str, private: str) -> None:
    """Move a private ledger an older ctx left under the workspace to its
    private place, so the command text in it leaves the repository. A file
    only; fail-open (the ledgers are bookkeeping, never evidence)."""
    try:
        # Never through a link: neither the file nor the ledger directory.
        if (not os.path.isfile(legacy) or os.path.islink(legacy)
                or os.path.islink(os.path.dirname(legacy))):
            return
        os.makedirs(os.path.dirname(private), mode=0o700, exist_ok=True)
        try:
            os.replace(legacy, private)
        except OSError:  # another filesystem: copy, then remove
            with open(legacy, "rb") as src:
                data = src.read()
            fd = os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as dst:
                dst.write(data)
            os.unlink(legacy)
    except OSError:
        pass


def ledger_file(reads_dir, name: str):
    """The file ``name`` for a caller holding a ``.ctx-session-reads``
    directory: the private location for a private ledger (falling back to a
    copy left under the workspace by an older ctx), else ``reads_dir/name``."""
    from pathlib import Path

    reads_dir = Path(reads_dir)
    if _is_private(name) or _force_private_all(reads_dir.parent):
        private = Path(session_reads_dir(reads_dir.parent, name))
        if private.exists() or not (reads_dir / name).exists():
            return private
    return reads_dir / name


def ensure_private_dir(path: str) -> None:
    """Create the parent of a ledger path; a private one only for the user."""
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)


_GITIGNORE_VERIFIED: set[str] = set()


def ensure_ledger_gitignore(workspace_root) -> None:
    """Ensure ``<workspace>/.ctx-session-reads/.gitignore`` ignores bookkeeping
    files when writing inside the workspace (no-op under private-ledger mode)."""
    if not workspace_root or _force_private_all(workspace_root):
        return
    try:
        ledger_root = os.path.join(str(workspace_root), LEDGER_DIR_NAME)
        if ledger_root in _GITIGNORE_VERIFIED and os.path.isdir(ledger_root):
            return
        gi = os.path.join(ledger_root, ".gitignore")
        if not os.path.exists(gi):
            os.makedirs(ledger_root, exist_ok=True)
            with open(gi, "w", encoding="utf-8") as fh:
                fh.write("*\n")
        if len(_GITIGNORE_VERIFIED) >= 256:
            _GITIGNORE_VERIFIED.clear()
        _GITIGNORE_VERIFIED.add(ledger_root)
    except OSError:
        pass


def surface_dir(workspace_root, *parts: str) -> str:
    """``<workspace_root>/.ctx-surface[/parts...]``, or under
    :func:`private_ledger_dir` when ``CTX_PRIVATE_LEDGERS_ALL`` is active."""
    if _force_private_all(workspace_root):
        return os.path.join(private_ledger_dir(workspace_root), "surface", *parts)
    return os.path.join(str(workspace_root), ".ctx-surface", *parts)


def collab_dir(workspace_root, *parts: str) -> str:
    """``<workspace_root>/.ctx/collab[/parts...]``, or under
    :func:`private_ledger_dir` when ``CTX_PRIVATE_LEDGERS_ALL`` is active."""
    if _force_private_all(workspace_root):
        return os.path.join(private_ledger_dir(workspace_root), "collab", *parts)
    return os.path.join(str(workspace_root), ".ctx", "collab", *parts)


def session_reads_path(workspace_root, *parts: str):
    """:func:`session_reads_dir` as a :class:`pathlib.Path`.

    A one-line adapter, not a second definition — every join still happens in
    :func:`session_reads_dir`. ``pathlib`` is imported here rather than at
    module scope because :mod:`ctx.hook` imports this module on its hot path
    and must not pay ~4 ms for ``pathlib`` per tool call; nothing on that path
    calls this function.
    """
    from pathlib import Path

    return Path(session_reads_dir(workspace_root, *parts))
