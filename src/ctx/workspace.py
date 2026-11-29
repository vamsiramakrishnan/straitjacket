"""Workspace resolution, identity, and path confinement (SPEC §5).

Absolute paths never leave this module in model-visible form; digests and
search results always use repo-relative POSIX paths.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ctx import CtxError, pathglob
from ctx.config import CONFIG_FILENAME, Config, load_config, load_ctxignore


class WorkspaceError(CtxError):
    pass


class AmbiguousWorkspaceError(WorkspaceError):
    pass


class PathEscapeError(WorkspaceError):
    """A path or symlink resolves outside the workspace root (invariant 6)."""


@dataclass(frozen=True)
class GitInfo:
    head: str | None
    remote: str | None  # normalized remote identity


@dataclass
class Workspace:
    root: Path  # absolute, internal use only — never emitted in digests
    workspace_id: str
    config: Config
    ignore_globs: tuple[str, ...]
    git: GitInfo | None
    alias: str | None = None

    def git_dirty(self) -> bool | None:
        """Worktree dirty state, computed on demand (spawns one git process).
        Kept off the resolution hot path — retrieval never needs it."""
        if self.git is None:
            return None
        try:
            out = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=self.root,
                capture_output=True,
                timeout=15,
            )
            return bool(out.stdout) if out.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None

    # ---------------------------------------------------------------- paths
    def confine(self, rel_or_abs: str | Path, *, must_exist: bool = False) -> Path:
        """Resolve a path against the workspace root and refuse any escape
        via ``..`` or symlinks unless policy explicitly allows it."""
        p = Path(rel_or_abs)
        candidate = p if p.is_absolute() else self.root / p
        root = self.root.resolve()
        try:
            resolved = candidate.resolve()
        except RuntimeError:
            raise PathEscapeError(
                f"symlink loop in path: {self.relativize_as_asked(p)!s}"
            ) from None
        if not self.config.workspace.allow_outside_root:
            if not resolved.is_relative_to(root):  # S5 ADOPT #5 (stdlib ≥3.9)
                raise PathEscapeError(
                    f"path resolves outside the workspace: {self.relativize(p)!s} "
                    "(pass --workspace <dir> or define an alias under [aliases] in ctx.toml)"
                )
            if not self.config.workspace.follow_symlinks:
                # Reject any symlink hop that leaves the workspace root, even
                # across multi-hop intra-workspace chains (e.g.
                # sub/hop1 -> hop2 -> /outside/back_inside -> ws/safe.txt)
                # whose final resolution lands back inside. Walk component by
                # component, expanding each symlink target one hop at a time
                # with a POSIX loop cap.
                root_abs = self.root.absolute()
                cand_abs = candidate.absolute()

                def _inside(target: Path) -> bool:
                    return target.is_relative_to(root) or target.is_relative_to(root_abs)

                def _rebase(target: Path) -> tuple[Path, list[str]]:
                    if target.is_relative_to(root):
                        return root, list(target.relative_to(root).parts)
                    if target.is_relative_to(root_abs):
                        return root, list(target.relative_to(root_abs).parts)
                    anchor = Path(target.anchor or "/")
                    parts = list(target.parts[1:] if target.anchor else target.parts)
                    return anchor, parts

                cur, pending = _rebase(cand_abs)
                hops = 0
                max_hops = 40
                while pending:
                    part = pending.pop(0)
                    if part in ("", "."):
                        continue
                    if part == "..":
                        cur = cur.parent
                        continue
                    nxt = cur / part
                    if nxt.is_symlink():
                        if not _inside(nxt):
                            raise PathEscapeError(
                                f"symlink escapes the workspace: {self.relativize_as_asked(nxt)!s}"
                            )
                        hops += 1
                        if hops > max_hops:
                            raise PathEscapeError(
                                f"symlink loop in path: {self.relativize_as_asked(nxt)!s}"
                            )
                        raw = Path(os.readlink(nxt))
                        base = raw if raw.is_absolute() else (cur / raw)
                        # Lexical normalization only — do NOT .resolve(), which
                        # would collapse an intermediate outside hop back inside.
                        hop = Path(os.path.normpath(base))
                        if not _inside(hop):
                            raise PathEscapeError(
                                f"symlink escapes the workspace: {self.relativize_as_asked(nxt)!s}"
                            )
                        if raw.is_absolute():
                            cur, raw_parts = _rebase(raw)
                            pending = raw_parts + pending
                        else:
                            # Guard against relative targets that bounce above root
                            # (e.g. ../../outside/../ws/file) before returning.
                            probe_cur = cur
                            for seg in raw.parts:
                                if seg in ("", "."):
                                    continue
                                if seg == "..":
                                    probe_cur = probe_cur.parent
                                    if not _inside(probe_cur):
                                        raise PathEscapeError(
                                            f"symlink escapes the workspace: {self.relativize_as_asked(nxt)!s}"
                                        )
                                else:
                                    probe_cur = probe_cur / seg
                            pending = list(raw.parts) + pending
                    else:
                        cur = nxt
        if must_exist and not resolved.exists():
            raise WorkspaceError(f"no such path in workspace: {self.relativize(p)!s}")
        return resolved

    def relativize(self, p: str | Path) -> str:
        """Repo-relative POSIX path for model-visible output.

        RESOLVES symlinks -- use it for the path bytes were read FROM. For
        the path the caller asked ABOUT, use ``relativize_as_asked``.
        """
        try:
            return Path(p).resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return Path(p).name

    def relativize_as_asked(self, p: str | Path) -> str:
        """Repo-relative POSIX path WITHOUT following symlinks.

        ``relativize`` resolves, which is right when the answer is about
        bytes and wrong when it is about identity: a snapshot of
        ``link.py`` recorded ``a.py``, so ``ctx q '... | outline'`` filed
        the symlink's outline under its target -- printing the target twice
        and the name the caller actually asked about not at all.

        Normalization is lexical (``..`` collapsed, no syscall), so the
        result is a repo-relative path that still names what was requested.
        """
        inside = self.rel_if_inside(p)
        return inside if inside is not None else self.relativize(p)

    def rel_if_inside(self, p: str | Path) -> str | None:
        """Repo-relative path, or None when it is not in this workspace.

        ``relativize`` and ``relativize_as_asked`` both fall back to
        ``Path(p).name`` for a path outside the root -- fine for a display
        label, and wrong for an ADDRESS: `/somewhere/else/test_sample.py`
        came back as `test_sample.py`, which reads as repo-relative and
        resolves to nothing. A test runner's traceback carries absolute
        paths and its files are often outside the workspace, so the fact
        extractors reach this constantly. None is the honest answer, and it
        lets the caller omit a location instead of inventing one.
        """
        raw = Path(p)
        base = raw if raw.is_absolute() else self.root / raw
        lex = Path(os.path.normpath(base))
        for root in (Path(os.path.normpath(self.root)), self.root.resolve()):
            try:
                return lex.relative_to(root).as_posix()
            except ValueError:
                continue
        return None

    def is_ignored(self, rel_path: str) -> bool:
        rel = rel_path.removeprefix("./")
        from ctx.secretpaths import is_credential_file

        if is_credential_file(rel):
            return True  # the guard's credential list, any letter case
        spec = self._ignore_spec()
        if spec is not None:
            # Real gitignore semantics (anchoring, dir patterns, negation)
            # via pathspec — the same matcher Black uses.
            return spec.match_file(rel) or spec.match_file(rel + "/")
        return self._is_ignored_fnmatch(rel)

    def _ignore_spec(self):
        cached = getattr(self, "_ignore_spec_cache", False)
        if cached is not False:
            return cached
        try:
            import pathspec

            try:
                spec = pathspec.PathSpec.from_lines("gitignore", self.ignore_globs)
            except KeyError:  # older pathspec releases
                spec = pathspec.PathSpec.from_lines("gitwildmatch", self.ignore_globs)
        except Exception:
            spec = None  # stdlib fallback keeps the harness functional
        self._ignore_spec_cache = spec
        return spec

    def _is_ignored_fnmatch(self, rel: str) -> bool:
        """Fallback for a broken pathspec install -- same dialect, one engine.

        Named for the stdlib module it used to call directly. It no longer
        does: raw fnmatch lets ``*`` cross ``/``, so this fallback disagreed
        with the pathspec path above it about what an ignore glob covers,
        and the retrieval-side matcher was a third opinion again. All three
        now go through ctx.pathglob.
        """
        for glob in self.ignore_globs:
            if pathglob.matches(rel, glob):
                return True
            # Directory patterns like `**/secrets/**` should also match the
            # directory itself and paths under a bare-name pattern.
            if glob.endswith("/**") and pathglob.matches(rel, glob[: -len("/**")]):
                return True
        return False

    # ---------------------------------------------------------------- files
    def list_files(self, subtree: str | None = None) -> list[str]:
        """Repo-relative file listing, respecting .gitignore (via git when
        available) plus .ctxignore. Deterministically sorted."""
        base = self.confine(subtree or ".", must_exist=True)
        if base.is_file():
            # File selector (repo:<path-to-file>): the corpus is that file.
            rel = self.relativize(base)
            return [] if self.is_ignored(rel) else [rel]
        rels: list[str] = []
        if self.git is not None and self.config.workspace.respect_gitignore:
            try:
                out = subprocess.run(
                    ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                    cwd=base,
                    capture_output=True,
                    timeout=30,
                    check=True,
                )
                prefix = "" if base == self.root else self.relativize(base) + "/"
                follow = self.config.workspace.follow_symlinks
                for name in out.stdout.decode("utf-8", "replace").split("\0"):
                    if not name:
                        continue
                    entry = base / name
                    # `is_file()` FOLLOWS the link, so this rung listed
                    # tracked symlinks regardless of the documented
                    # `follow_symlinks = false` -- the walk rung honours it
                    # and this one did not, so the file set depended on
                    # whether git happened to be available.
                    if not follow and entry.is_symlink():
                        continue
                    if entry.is_file():
                        rels.append(prefix + Path(name).as_posix())
            except (OSError, subprocess.SubprocessError):
                rels = self._walk(base)
        else:
            rels = self._walk(base)
        return sorted(r for r in rels if not self.is_ignored(r))

    def _walk(self, base: Path) -> list[str]:
        rels: list[str] = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d != ".git" and not self.is_ignored(self.relativize(Path(dirpath) / d))
            )
            for fn in filenames:
                full = Path(dirpath) / fn
                if full.is_symlink() and not self.config.workspace.follow_symlinks:
                    continue
                rels.append(self.relativize(full))
        return rels


# ------------------------------------------------------- cache invalidation
def stat_fingerprint(root: Path | str, rels, h) -> None:
    """Fold the on-disk state of ``rels`` (repo-relative) into ``h``.

    The shared cache/guard invalidation basis in the harness. Metadata remains
    part of the key, but it is not sufficient evidence of identity: overlay
    and network filesystems can expose coarse or unchanged ctime values across
    a same-size edit whose mtime is restored. That made a nominally stronger
    ``(size, mtime, ctime)`` key serve stale maps and, worse, let the rewrite
    guard trust changed source.

    The basis is therefore ``(rel, size, mtime_ns, ctime_ns, sha256(bytes))``.
    Reading source is more work than a stat-only key, but correctness and the
    rewrite guard's safety boundary cannot depend on filesystem timestamp
    resolution. Callers that already own a content hash (``skeleton``) retain
    their direct content-addressed key and do not use this helper.

    An unstattable path folds in as ``missing`` rather than being skipped.
    Skipping made a vanished file hash identically to a workspace where it
    had never existed, which is tolerable for a cache that will be rebuilt
    and not tolerable for a guard that is being asked whether the worktree
    moved. Recording it is strictly stronger and costs one line; the
    traversal order is the caller's, so the caller owns determinism.
    """
    base = Path(root)
    for rel in rels:
        try:
            st = (base / rel).stat()
        except OSError:
            h.update(f"{rel}|missing\n".encode("utf-8"))
            continue
        try:
            content_id = hashlib.sha256((base / rel).read_bytes()).hexdigest()
        except OSError:
            h.update(f"{rel}|unreadable\n".encode("utf-8"))
            continue
        h.update(
            f"{rel}|{st.st_size}|{st.st_mtime_ns}|{st.st_ctime_ns}|{content_id}\n".encode(
                "utf-8"
            )
        )


# ------------------------------------------------------------------ identity
def _git_toplevel(path: Path) -> Path | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=path,
            capture_output=True,
            timeout=10,
        )
        if out.returncode == 0:
            top = out.stdout.decode().strip()
            if top:
                return Path(top)
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _git_dir(root: Path) -> Path | None:
    git_path = root / ".git"
    if git_path.is_dir():
        return git_path
    if git_path.is_file():  # worktree / submodule gitdir pointer
        try:
            content = git_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if content.startswith("gitdir: "):
            target = Path(content[len("gitdir: ") :])
            return target if target.is_absolute() else (root / target).resolve()
    return None


def _git_common_dir(git_dir: Path) -> Path:
    """Resolve the shared git common directory for a worktree gitdir.

    In a linked git worktree, ``.git`` points to ``<main>/.git/worktrees/<name>``
    whose ``commondir`` file points to the shared ``.git`` directory holding
    ``config``, ``refs/``, and ``packed-refs``. For a regular checkout or a
    submodule without ``commondir``, ``git_dir`` itself is the common directory.
    """
    common_file = git_dir / "commondir"
    if common_file.is_file():
        try:
            raw = common_file.read_text(encoding="utf-8").strip()
            if raw:
                target = Path(raw)
                return target.resolve() if target.is_absolute() else (git_dir / target).resolve()
        except (OSError, UnicodeDecodeError):
            pass
    return git_dir


def _git_common_repo_root(root: Path) -> Path | None:
    """For a linked git worktree, return the shared repository root derived from
    its ``commondir`` (the parent of ``.git`` for standard repos, or the bare
    ``commondir`` itself). Returns None for regular checkouts, submodules, and
    non-git directories."""
    git_dir = _git_dir(root)
    if git_dir is None:
        return None
    common_dir = _git_common_dir(git_dir)
    if common_dir == git_dir:
        return None
    return common_dir.parent.resolve() if common_dir.name == ".git" else common_dir.resolve()


def _git_info(root: Path) -> GitInfo | None:
    """Latency-critical path: git identity from direct file reads — HEAD,
    refs, packed-refs, and config — with zero subprocess spawns."""
    git_dir = _git_dir(root)
    if git_dir is None:
        return None
    common_dir = _git_common_dir(git_dir)
    ref_dirs = (git_dir, common_dir) if common_dir != git_dir else (git_dir,)

    head: str | None = None
    try:
        head_content = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if head_content.startswith("ref: "):
            ref = head_content[len("ref: ") :]
            for base_dir in ref_dirs:
                ref_path = base_dir / ref
                if ref_path.is_file():
                    head = ref_path.read_text(encoding="utf-8").strip() or None
                    break
            if head is None:
                for base_dir in (common_dir, git_dir) if common_dir != git_dir else (git_dir,):
                    packed = base_dir / "packed-refs"
                    if packed.is_file():
                        for line in packed.read_text(encoding="utf-8").splitlines():
                            if line.startswith("#") or line.startswith("^"):
                                continue
                            if line.endswith(" " + ref):
                                head = line.split(" ", 1)[0]
                                break
                        if head is not None:
                            break
        elif len(head_content) >= 40:
            head = head_content  # detached HEAD
    except (OSError, UnicodeDecodeError):
        pass

    remote: str | None = None
    config_path = common_dir / "config"
    if not config_path.is_file() and common_dir != git_dir:
        config_path = git_dir / "config"
    try:
        in_origin = False
        for line in config_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("["):
                in_origin = line.replace(" ", "") in ('[remote"origin"]',)
            elif in_origin and line.startswith("url"):
                _, _, value = line.partition("=")
                remote = normalize_remote(value.strip())
                break
    except (OSError, UnicodeDecodeError):
        pass

    return GitInfo(head=head, remote=remote)


def normalize_remote(url: str) -> str:
    """Normalize git remote identity: strip scheme, credentials, and .git."""
    u = url.strip()
    if u.startswith("git@"):
        u = u[len("git@") :].replace(":", "/", 1)
    for scheme in ("https://", "http://", "ssh://", "git://"):
        if u.startswith(scheme):
            u = u[len(scheme) :]
    if "@" in u.split("/", 1)[0]:
        u = u.split("@", 1)[1]
    if u.endswith(".git"):
        u = u[: -len(".git")]
    return u.lower()


def stable_workspace_id(root: Path, config: Config, git: GitInfo | None) -> str:
    """Opaque workspace id. With a committed ``repo_key`` (or a normalized
    remote) the id is stable across clones; otherwise linked git worktrees
    derive identity from their shared repo common root and standalone
    workspaces derive from the local root path (never emitted as a path)."""
    common_root = _git_common_repo_root(root)
    seed = (
        config.repo_key
        or (git.remote if git else None)
        or str((common_root or root).resolve())
    )
    return "ws_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


# ----------------------------------------------------------------- resolver
def resolve_workspace(
    explicit: str | None = None,
    *,
    cwd: Path | None = None,
    hook_workspace_paths: list[str] | None = None,
    target_path: str | None = None,
) -> Workspace:
    """SPEC §5.1 resolution order:

    1. explicit ``--workspace``;
    2. longest containing hook workspacePath vs target/cwd;
    3. nearest ancestor containing ``ctx.toml`` (stopping at the nearest
       ``.git`` repository/worktree boundary so an ancestor checkout's
       uncommitted ``ctx.toml`` cannot hijack a nested linked worktree);
    4. ``git rev-parse --show-toplevel``;
    5. nearest ancestor containing ``.agents/``;
    6. cwd as plain-folder workspace.
    """
    cwd = (cwd or Path.cwd()).resolve()

    root: Path | None = None
    if explicit:
        root = Path(explicit).expanduser().resolve()
        if not root.is_dir():
            raise WorkspaceError(f"--workspace is not a directory: {explicit}")
    elif hook_workspace_paths:
        probe = Path(target_path).expanduser().resolve() if target_path else cwd
        candidates = []
        for wp in hook_workspace_paths:
            wpr = Path(wp).expanduser().resolve()
            if wpr == probe or wpr in probe.parents:
                candidates.append(wpr)
        if candidates:
            root = max(candidates, key=lambda p: len(p.parts))
        elif len(hook_workspace_paths) == 1:
            root = Path(hook_workspace_paths[0]).expanduser().resolve()
        else:
            raise AmbiguousWorkspaceError(
                "multiple workspaces are plausible; pass --workspace or ws:<alias>"
            )

    if root is None:
        for anc in [cwd, *cwd.parents]:
            if (anc / CONFIG_FILENAME).is_file():
                root = anc
                break
            if _git_dir(anc) is not None:
                root = anc
                break
    if root is None:
        root = _git_toplevel(cwd)
    if root is None:
        for anc in [cwd, *cwd.parents]:
            if (anc / ".agents").is_dir():
                root = anc
                break
    if root is None:
        root = cwd

    common_root = _git_common_repo_root(root)
    config = load_config(root, fallback_root=common_root)
    git = _git_info(root)
    workspace_id = stable_workspace_id(root, config, git)
    # Store selection remains lazy (workspace discovery is read-only), but the
    # Store now has enough context to honor [store].backend and negotiate a
    # durable workspace-local fallback in restricted environments.
    from ctx.store import register_workspace_store

    register_workspace_store(workspace_id, root, config.store.backend)
    return Workspace(
        root=root,
        workspace_id=workspace_id,
        config=config,
        ignore_globs=load_ctxignore(root, fallback_root=common_root),
        git=git,
    )
