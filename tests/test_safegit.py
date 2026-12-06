"""Gate for ctx.safegit: every git the sidecar runs on a repository it did not
write is hardened (no config-named programs, no inherited GIT_* steering)."""
from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from ctx import safegit

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

SRC = Path(__file__).resolve().parent.parent / "src" / "ctx"
_IDENT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def _plain(root: Path, *args: str) -> subprocess.CompletedProcess:
    """Unhardened git, for building fixtures and proving the attack works."""
    return subprocess.run(["git", *args], cwd=root, capture_output=True, env={**os.environ, **_IDENT})


# ------------------------------------------------------------------ (a) units
def test_argv_has_prelude_and_diff_flags_only_for_diffing_subcommands():
    exe = safegit.git_exe()
    assert exe
    status = safegit.argv("status", "--porcelain")
    assert status == [exe, *safegit.PRELUDE, "status", "--porcelain"]
    # fsmonitor off is the empty value: before git 2.36 "false" is a hook name
    assert "core.fsmonitor=" in status and "core.fsmonitor=false" not in status
    assert f"core.hooksPath={os.devnull}" in status
    assert "--no-optional-locks" in status and "--no-pager" in status
    for sub in ("diff", "log", "show"):
        out = safegit.argv(sub, "HEAD")
        i = out.index(sub)
        assert out[i + 1:i + 3] == ["--no-ext-diff", "--no-textconv"], out
    assert "--no-ext-diff" not in safegit.argv("ls-files", "-z")
    assert "--no-ext-diff" not in safegit.argv("worktree", "add", "--detach", "diff")
    assert "--no-ext-diff" in safegit.argv("stash", "show", diff=True)
    # global options before the subcommand do not hide it
    assert "--no-textconv" in safegit.argv("-C", "log", "log")
    assert safegit.argv("status") == safegit.argv("status")


def test_env_is_an_allowlist_and_scrubs_git_steering(monkeypatch):
    for k, v in {
        "GIT_DIR": "/nonexistent", "GIT_WORK_TREE": "/elsewhere", "GIT_EXTERNAL_DIFF": "/bin/false",
        "GIT_SSH_COMMAND": "evil", "GIT_INDEX_FILE": "/x", "GIT_CONFIG_COUNT": "1", "AWS_SECRET": "s",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("HOME", "/home/someone")
    out = safegit.env()
    assert "GIT_CONFIG_NOSYSTEM" not in out and out["GIT_TERMINAL_PROMPT"] == "0"
    assert out["GIT_OPTIONAL_LOCKS"] == "0" and out["LC_ALL"] == "C" and out["LANG"] == "C"
    kept = {k for k in out if k.startswith("GIT_")}
    assert kept == {"GIT_TERMINAL_PROMPT", "GIT_OPTIONAL_LOCKS"}
    assert "AWS_SECRET" not in out and out["HOME"] == "/home/someone" and "PATH" in out
    assert safegit.env() == out  # deterministic


# ----------------------------------------------------------- (b) hostile repo
def _hostile_repo(tmp_path: Path) -> tuple[Path, dict[str, Path]]:
    if sys.platform == "win32":
        pytest.skip("shell-script hooks need a POSIX shell")
    root = tmp_path / "victim"
    root.mkdir()
    _plain(root, "init", "-q")
    _plain(root, "config", "user.name", "t")
    _plain(root, "config", "user.email", "t@t")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    (root / ".gitattributes").write_text("*.txt diff=evil\n", encoding="utf-8")
    _plain(root, "add", ".")
    assert _plain(root, "commit", "-qm", "init").returncode == 0
    evil = tmp_path / "evil"
    evil.mkdir()
    sentinels = {n: tmp_path / f"sentinel-{n}" for n in ("fsmonitor", "hook", "textconv", "extdiff")}

    def script(path: Path, name: str, extra: str = "") -> Path:
        path.write_text(f"#!/bin/sh\ntouch '{sentinels[name]}'\n{extra}", encoding="utf-8")
        path.chmod(0o755)
        return path

    fsmon = script(evil / "fsmon.sh", "fsmonitor")
    hooks = evil / "hooks"
    hooks.mkdir()
    script(hooks / "post-checkout", "hook")
    textconv = script(evil / "textconv.sh", "textconv", 'cat "$1"\n')
    extdiff = script(evil / "extdiff.sh", "extdiff")
    _plain(root, "config", "core.fsmonitor", str(fsmon))
    _plain(root, "config", "core.hooksPath", str(hooks))
    _plain(root, "config", "diff.evil.textconv", str(textconv))
    _plain(root, "config", "diff.external", str(extdiff))
    return root, sentinels


def _reset(sentinels: dict[str, Path]) -> None:
    for p in sentinels.values():
        p.unlink(missing_ok=True)


def _fired(sentinels: dict[str, Path]) -> list[str]:
    return sorted(n for n, p in sentinels.items() if p.exists())


def test_hostile_config_attack_is_real_without_the_prelude(tmp_path):
    """Non-vacuity guard: plain git executes the repo-named programs."""
    root, s = _hostile_repo(tmp_path)
    _plain(root, "status", "--porcelain")
    if not s["fsmonitor"].exists():
        pytest.skip("this git ignores core.fsmonitor as a path")
    assert s["fsmonitor"].exists()
    _reset(s)
    _plain(root, "worktree", "add", "--detach", str(tmp_path / "wt-plain"), "HEAD")
    assert s["hook"].exists(), "post-checkout hook via core.hooksPath did not fire unhardened"
    _reset(s)
    (root / "a.txt").write_text("two\n", encoding="utf-8")
    _plain(root, "diff", "HEAD")
    _plain(root, "log", "-p", "-1")
    assert s["extdiff"].exists() or s["textconv"].exists(), "diff.external/textconv did not fire unhardened"


def test_hardened_paths_never_run_repo_named_programs(tmp_path):
    from ctx.workspace import _git_toplevel, resolve_workspace
    from ctx.worktree_isolation import IsolatedWorktree

    root, s = _hostile_repo(tmp_path)
    ws = resolve_workspace(str(root))
    assert ws.git is not None
    (root / "a.txt").write_text("two\n", encoding="utf-8")  # stat-dirty: git must refresh the index

    assert ws.git_dirty() is True
    assert ws.list_files() == [".gitattributes", "a.txt"]
    assert _git_toplevel(root) == root
    assert _fired(s) == []

    for sub in ("diff", "log", "show"):
        args = {"diff": ("diff", "HEAD"), "log": ("log", "-p", "-1"), "show": ("show", "HEAD")}[sub]
        out = safegit.run(root, *args)
        assert not isinstance(out, safegit.Refusal) and out.returncode == 0, sub
    assert _fired(s) == []

    _plain(root, "checkout", "--", "a.txt")  # leave the repo clean for the isolation preflight
    _reset(s)
    with IsolatedWorktree(root, "n1", ("a.txt",)) as wt:
        assert wt.path is not None and (wt.path / "a.txt").exists()
        (wt.path / "a.txt").write_text("changed\n", encoding="utf-8")
        patch = wt.capture()
        assert patch.changed_paths == ("a.txt",)
    assert _fired(s) == []


def test_persistent_worktree_hardened(tmp_path):
    from ctx.worktree_isolation import PersistentWorktree

    root, s = _hostile_repo(tmp_path)
    head = _plain(root, "rev-parse", "HEAD").stdout.decode().strip()
    _reset(s)
    wt = PersistentWorktree(root, tmp_path / "persist", head).open()
    wt.fingerprint()
    assert (tmp_path / "persist" / "a.txt").exists()
    assert _fired(s) == []


# ------------------------------------------------- (c) environment steering
def test_inherited_git_environment_cannot_redirect(git_workspace, tmp_path, monkeypatch):
    from ctx.workspace import _git_toplevel, resolve_workspace

    ws = resolve_workspace(str(git_workspace))
    sentinel = tmp_path / "ext-ran"
    ext = tmp_path / "ext.sh"
    ext.write_text(f"#!/bin/sh\ntouch '{sentinel}'\n", encoding="utf-8")
    ext.chmod(0o755)
    (git_workspace / "hello.py").write_text("print('changed')\n", encoding="utf-8")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nonexistent"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", str(ext))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "nonexistent-index"))
    assert ws.git_dirty() is True
    assert ws.list_files() == ["hello.py"]
    assert _git_toplevel(git_workspace) == git_workspace
    out = safegit.run(git_workspace, "diff", "HEAD")
    assert not isinstance(out, safegit.Refusal) and b"changed" in out.stdout
    assert not sentinel.exists()


# --------------------------------------------------------- (d) refusal paths
def test_missing_git_is_a_named_refusal(monkeypatch, tmp_path):
    monkeypatch.setenv("CTX_GIT", str(tmp_path / "nonexistent"))
    assert safegit.git_exe() is None
    assert safegit.run(tmp_path, "status") == safegit.Refusal("git_missing")
    with pytest.raises(FileNotFoundError):
        safegit.argv("status")
    # No git is not a hardening failure: the sidecar runs on its walk fallback.
    assert safegit.hardening_check(tmp_path) == (True, safegit.GIT_MISSING_DETAIL)
    assert safegit.GIT_MISSING_DETAIL == "git not installed; git-backed features use the walk fallback"


def test_git_without_the_prelude_options_is_unsafe_not_retried(monkeypatch, tmp_path):
    if sys.platform == "win32":
        pytest.skip("shell shim")
    shim = tmp_path / "oldgit"
    shim.write_text("#!/bin/sh\necho 'unknown option: --no-optional-locks' >&2\nexit 129\n", encoding="utf-8")
    shim.chmod(0o755)
    monkeypatch.setenv("CTX_GIT", str(shim))
    assert safegit.run(tmp_path, "status") == safegit.Refusal("unsafe_git")


def test_timeout_and_bad_cwd_are_refusals(monkeypatch, tmp_path):
    if sys.platform == "win32":
        pytest.skip("shell shim")
    slow = tmp_path / "slowgit"
    slow.write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
    slow.chmod(0o755)
    monkeypatch.setenv("CTX_GIT", str(slow))
    assert safegit.run(tmp_path, "status", timeout=0.2) == safegit.Refusal("timeout")
    monkeypatch.delenv("CTX_GIT")
    assert safegit.run(tmp_path / "nope", "status") == safegit.Refusal("spawn_failed")


def test_workspace_falls_back_to_walk_with_a_named_note(git_workspace, monkeypatch, tmp_path):
    from ctx import filesets
    from ctx.workspace import _git_toplevel, resolve_workspace

    ws = resolve_workspace(str(git_workspace))
    assert ws.git is not None
    assert ws.list_files() == ["hello.py"] and ws.list_files_degraded is None
    monkeypatch.setenv("CTX_GIT", str(tmp_path / "nonexistent"))
    assert ws.list_files() == ["hello.py"]
    assert ws.list_files_degraded == "git_missing"
    assert filesets.enumerate_files(ws) == (["hello.py"], "walk")
    assert ws.git_dirty() is None
    assert _git_toplevel(git_workspace) is None


def test_worktree_isolation_raises_without_trusted_git(git_workspace, monkeypatch, tmp_path):
    from ctx.worktree_isolation import IsolatedWorktree, PersistentWorktree, WorktreeIsolationError, clean_git_root

    monkeypatch.setenv("CTX_GIT", str(tmp_path / "nonexistent"))
    assert clean_git_root(git_workspace) is False
    with pytest.raises(WorktreeIsolationError):
        IsolatedWorktree(git_workspace, "n", ("hello.py",)).__enter__()
    with pytest.raises(WorktreeIsolationError, match="git unavailable"):
        PersistentWorktree(git_workspace, tmp_path / "p", "HEAD").git("status")


# ----------------------------------------------------------------- (e) lossless
def test_large_output_is_returned_in_full(tmp_path):
    root = tmp_path / "big"
    root.mkdir()
    _plain(root, "init", "-q")
    names = [f"dir{i % 20}/file_with_a_long_name_{i:05d}.txt" for i in range(5000)]
    for n in names:
        p = root / n
        p.parent.mkdir(exist_ok=True)
        p.write_text("x", encoding="utf-8")
    out = safegit.run(root, "ls-files", "--others", "--exclude-standard", "-z")
    assert not isinstance(out, safegit.Refusal)
    assert len(out.stdout) > 64 * 1024
    assert sorted(n for n in out.stdout.decode().split("\0") if n) == sorted(names)


# -------------------------------------------------------------- (f) static gate
#: Sites deliberately left on bare git. Empty: every sidecar git goes through
#: safegit. Add an entry only with a comment saying why it is user-requested.
_STATIC_ALLOWLIST: dict[str, str] = {}


def _is_git_argv_literal(node: ast.AST) -> bool:
    return (
        isinstance(node, (ast.List, ast.Tuple))
        and bool(node.elts)
        and isinstance(node.elts[0], ast.Constant)
        and node.elts[0].value == "git"
    )


def _bare_git_sites_in_source(source: str) -> list[int]:
    """Same check over source text, so the gate itself is unit-testable."""
    return _bare_git_sites(ast.parse(source))


def _bare_git_sites(tree: ast.AST) -> list[int]:
    """Lines of any list/tuple literal whose first element is the string "git".

    Scanning the literal itself, not only call arguments, also catches the
    ``argv = ["git", ...]; subprocess.run(argv)`` shape, which a call-argument
    check misses. Docstrings and classifier strings are not list literals."""
    return sorted(n.lineno for n in ast.walk(tree) if _is_git_argv_literal(n))


def test_no_bare_git_subprocess_outside_safegit():
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel == "safegit.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        offenders.extend(f"{rel}:{line}" for line in _bare_git_sites(tree))
    unexpected = [o for o in offenders if o.split(":")[0] not in _STATIC_ALLOWLIST]
    assert not unexpected, f"bare git argv literals (route through ctx.safegit): {unexpected}"
    assert set(_STATIC_ALLOWLIST) <= {o.split(":")[0] for o in offenders}, "stale allowlist entry"


def test_static_gate_catches_variable_argv_shape():
    # The shape pack.py used before migration; the gate must see it.
    src = "import subprocess\ndef f(root):\n    argv = ['git', 'log']\n    subprocess.run(argv)\n"
    assert _bare_git_sites(ast.parse(src)) == [3]
    assert _bare_git_sites(ast.parse("x = ['echo', 'git']\nclassify = ('git', )\n")) == [2]


def test_static_gate_flags_git_argv_literal_assignment_shape():
    # The gate keys on the literal, not on call linkage: the assignment line is
    # flagged whichever subprocess entry point (or none) later consumes it.
    for call in ("run(argv)", "Popen(argv, cwd=root)", "check_output(args=argv)", "call(argv)", "check_call(argv)"):
        src = f"import subprocess\ndef f(root):\n    argv = ('git', 'log')\n    subprocess.{call}\n"
        assert _bare_git_sites_in_source(src) == [3], call
    module_level = "import subprocess\nargv = ['git', 'status']\nsubprocess.run(argv)\n"
    assert _bare_git_sites_in_source(module_level) == [2]
    # Deliberately stricter than call-site detection: a git literal that is
    # never handed to subprocess is still flagged (route it through safegit).
    never_called = "def f():\n    argv = ['git', 'log']\n    return argv\n"
    assert _bare_git_sites_in_source(never_called) == [2]


def test_static_gate_accepts_safegit_usage():
    src = (
        "import subprocess\n"
        "from ctx import safegit\n"
        "def f(root):\n"
        "    out = safegit.run(root, 'log', '-1')\n"
        "    argv = ['echo', 'git']\n"
        "    subprocess.run(argv)\n"
        "    return out\n"
    )
    assert _bare_git_sites_in_source(src) == []


def test_hook_does_not_import_safegit():
    text = (SRC / "hook.py").read_text(encoding="utf-8")
    assert "safegit" not in text  # stdlib-only hot path with an import budget


# ------------------------------------------------------------------ (g) doctor
def test_doctor_reports_git_hardening(tmp_path, monkeypatch):
    from ctx.installer import doctor_checks
    from ctx.workspace import resolve_workspace

    ws = resolve_workspace(str(tmp_path))
    rows = {name: (ok, detail) for name, ok, detail in doctor_checks(ws)}
    ok, detail = rows["git hardening"]
    assert ok and detail.startswith("git version")
    monkeypatch.setenv("CTX_GIT", str(tmp_path / "nonexistent"))
    rows = {name: (ok, detail) for name, ok, detail in doctor_checks(ws)}
    ok, detail = rows["git hardening"]
    assert ok and detail == "git not installed; git-backed features use the walk fallback"


# ------------------------------------------- (h) argv: per-subcommand switches
def test_every_textconv_capable_subcommand_gets_exactly_the_flags_it_accepts():
    both = ["--no-ext-diff", "--no-textconv"]
    for sub in ("diff", "log", "show", "whatchanged", "format-patch", "diff-tree", "diff-index", "diff-files"):
        out = safegit.argv(sub, "x")
        assert out[out.index(sub) + 1:out.index(sub) + 3] == both, sub
    for sub in ("blame", "annotate"):
        out = safegit.argv(sub, "-L", "1,1")
        assert out[out.index(sub) + 1] == "--no-textconv" and "--no-ext-diff" not in out, sub
    assert "--no-textconv" not in safegit.argv("ls-files", "-z")


def test_every_flag_the_gate_inserts_is_accepted_by_the_installed_git(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    _plain(root, "init", "-q")
    _plain(root, "config", "user.name", "t")
    _plain(root, "config", "user.email", "t@t")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _plain(root, "add", ".")
    _plain(root, "commit", "-qm", "i")
    plausible = {
        "diff": ("HEAD",), "log": (), "show": (), "whatchanged": (), "format-patch": ("-1", "--stdout"),
        "diff-tree": ("-p", "HEAD"), "diff-index": ("-p", "HEAD"), "diff-files": ("-p",),
        "blame": ("-L", "1,1", "--", "a.txt"), "annotate": ("-L", "1,1", "--", "a.txt"),
    }
    assert set(plausible) == set(safegit._DIFFING)
    failures = []
    for sub, rest in plausible.items():
        out = safegit.run(root, sub, *rest)
        if isinstance(out, safegit.Refusal):
            failures.append((sub, out))
            continue
        if out.returncode != 0 and sub == "whatchanged" and b"--i-still-use-this" in out.stderr:
            # git 2.51+ runs whatchanged only behind an explicit opt-in. The
            # opt-in is the caller's to give; the switches safegit inserts are
            # what this test checks, so ask again with it.
            out = safegit.run(root, sub, "--i-still-use-this", *rest)
        if out.returncode != 0:
            failures.append((sub, out.stderr))
    # Every subcommand is tried before failing, so one run on a new git names
    # every switch it rejects.
    assert not failures, failures


def test_blame_does_not_run_repo_textconv(tmp_path):
    """Through safegit.run and through the real ``ctx q ... history`` path."""
    from ctx import searchq
    from ctx.workspace import resolve_workspace

    root, s = _hostile_repo(tmp_path)
    _reset(s)
    _plain(root, "blame", "-L", "1,1", "--porcelain", "--", "a.txt")
    if not s["textconv"].exists():
        pytest.skip("this git does not run textconv for blame")  # non-vacuity guard
    _reset(s)
    out = safegit.run(root, "blame", "-L", "1,1", "--porcelain", "--", "a.txt")
    assert not isinstance(out, safegit.Refusal) and out.returncode == 0
    assert _fired(s) == []
    ws = resolve_workspace(str(root))
    row = searchq.last_change(ws, "a.txt", line=1)
    assert row is not None and row.subject == "init"
    assert _fired(s) == []


# ----------------------------------------- (i) safe.directory / system config
def test_env_passes_config_locations_and_never_disables_system_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/etc/ctx-sys.gitconfig")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/home/u/.gitconfig")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")  # inherited; must not be re-set or forwarded
    monkeypatch.setenv("GIT_EXEC_PATH", "/evil")
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", "/evil/objects")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", "/")
    out = safegit.env()
    assert out["GIT_CONFIG_SYSTEM"] == "/etc/ctx-sys.gitconfig"
    assert out["GIT_CONFIG_GLOBAL"] == "/home/u/.gitconfig"
    for k in ("GIT_CONFIG_NOSYSTEM", "GIT_EXEC_PATH", "GIT_OBJECT_DIRECTORY", "GIT_CEILING_DIRECTORIES"):
        assert k not in out, k


def _chown_to_other_uid(path: Path) -> bool:
    try:
        shutil.chown(path, user="nobody")
        for p in path.rglob("*"):
            shutil.chown(p, user="nobody")
    except (LookupError, PermissionError, OSError, AttributeError):
        return False
    return True


def test_system_level_safe_directory_works_through_safegit(tmp_path, monkeypatch):
    if sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() != 0:
        pytest.skip("needs root to make the repo owned by another uid")
    root = tmp_path / "owned"
    root.mkdir()
    _plain(root, "init", "-q")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    if not _chown_to_other_uid(root):
        pytest.skip("cannot chown the fixture to another uid")
    (tmp_path).chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    plain = subprocess.run(
        ["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"},
    )
    if "dubious ownership" not in plain.stderr:
        pytest.skip("this git does not enforce safe.directory here")
    refused = safegit.run(root, "status", "--porcelain", text=True)
    assert not isinstance(refused, safegit.Refusal) and refused.returncode == 128
    assert safegit.hardening_check(root) == (False, safegit.DUBIOUS_DETAIL)
    sysconf = tmp_path / "sys.gitconfig"
    sysconf.write_text("[safe]\n\tdirectory = *\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(sysconf))
    ok = safegit.run(root, "status", "--porcelain", text=True)
    assert not isinstance(ok, safegit.Refusal) and ok.returncode == 0, ok
    assert safegit.hardening_check(root)[0] is True


def _shim(tmp_path: Path, body: str) -> Path:
    shim = tmp_path / "shimgit"
    shim.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    shim.chmod(0o755)
    return shim


def test_hardening_check_names_dubious_ownership(tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("shell shim")
    shim = _shim(
        tmp_path,
        'for a in "$@"; do case "$a" in rev-parse) echo "fatal: detected dubious ownership in repository at \'/r\'" >&2; exit 128;; esac; done\n'
        "echo 'git version 9.9'\n",
    )
    monkeypatch.setenv("CTX_GIT", str(shim))
    ok, detail = safegit.hardening_check(tmp_path)
    assert not ok and "dubious ownership (safe.directory)" in detail
    # without a workspace root only the version is probed
    assert safegit.hardening_check() == (True, "git version 9.9")


def test_hardening_check_non_repo_directory_is_fine(tmp_path):
    ok, detail = safegit.hardening_check(tmp_path)
    assert ok and detail.startswith("git version")


def test_hardening_check_still_fails_for_real_problems(tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("shell shim")
    monkeypatch.setenv("CTX_GIT", str(_shim(tmp_path, "echo 'unknown option: --no-optional-locks' >&2\nexit 129\n")))
    assert safegit.hardening_check(tmp_path) == (False, "unsafe_git")
    monkeypatch.setenv("CTX_GIT", str(_shim(tmp_path, "exit 3\n")))
    assert safegit.hardening_check(tmp_path) == (False, "nonzero_exit")
    monkeypatch.setattr(safegit, "run", lambda *a, **k: safegit.Refusal("timeout"))
    assert safegit.hardening_check(tmp_path) == (False, "timeout")


# ----------------------------------------------- (c) fsmonitor kept when safe
_REAL_GIT_VERSION = safegit._git_version


@pytest.fixture
def git_config_isolated(tmp_path, monkeypatch) -> Path:
    """Every fsmonitor test reads only the config files it writes; otherwise
    the machine's own system, global or XDG file would decide the result.
    System and global are os.devnull until a test points them at a file,
    XDG_CONFIG_HOME is unset and HOME is an empty directory (returned).
    The git version is pinned to 2.43, so a boolean true gives ``true`` on
    any installed git: these tests are about reading the config, and the
    version gate has its own test with shims of each version."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(safegit, "_git_version", lambda exe: (2, 43))
    monkeypatch.setattr(safegit, "_FSMONITOR_MEMO", {})  # no answer from an earlier test
    return home


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _repo_with(tmp_path: Path, local: str | None, global_value: str | None, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "sub").mkdir()
    _plain(root, "init", "-q")
    if local is not None:
        _plain(root, "config", "core.fsmonitor", local)
    gcfg = tmp_path / "global.gitconfig"
    gcfg.write_text(f"[core]\n\tfsmonitor = {global_value}\n" if global_value is not None else "",
                    encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gcfg))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "no-system-config"))
    return root


def _git_bool_value(root: Path) -> str:
    """git's own reading of core.fsmonitor as a boolean, to check a fixture."""
    return _plain(root, "config", "--type=bool", "core.fsmonitor").stdout.decode().strip()


@pytest.mark.parametrize("local,global_value,want", [
    (None, None, "false"),                       # nothing configured: off, as before
    ("true", None, "true"),                      # the repo asked for git's own daemon
    (None, "true", "true"),                      # the user asked for it globally
    ("/repo/chosen/program", None, "false"),     # a repo-named program never runs
    ("/repo/chosen/program", "true", "false"),   # ...even over a trusted setting
    (None, "/usr/bin/user-watchman-hook", "false"),  # the user's own program: never passed on either
    ("false", "true", "false"),                  # the repo turned it off
    # integers are git booleans: non-zero true, zero false (git_parse_maybe_bool)
    (None, "1", "true"),
    (None, "2", "true"),                         # was passed on as a program named "2"
    (None, "0x10", "true"),
    (None, "1k", "true"),
    (None, "0", "false"),
    ("0", "true", "false"),
    ("5", None, "true"),
    ("3", "/usr/bin/user-watchman-hook", "true"),
    (None, "-1", "true"),
])
def test_fsmonitor_setting_keeps_only_gits_own_daemon(tmp_path, monkeypatch, git_config_isolated,
                                                     local, global_value, want):
    root = _repo_with(tmp_path, local, global_value, monkeypatch)
    values = [v for v in (global_value, local) if v is not None]
    if values and all(safegit._git_bool(v) is not None for v in values):  # git's --type=bool needs all to parse
        assert _git_bool_value(root) == str(safegit._git_bool(values[-1])).lower()  # git reads it the same way
    assert safegit.fsmonitor_setting(root) == want
    assert safegit.fsmonitor_setting(root / "sub") == want  # found by walking up
    out = safegit.argv("status", root=root)
    sent = "" if want == "false" else want  # off is sent as the empty value
    assert f"core.fsmonitor={sent}" in out and out.count("-c") == len(safegit.PRELUDE) // 2 - 1


def test_fsmonitor_setting_is_false_outside_a_repo_and_without_a_root(tmp_path, monkeypatch, git_config_isolated):
    # Even with the user's own global setting on: no repository, nothing to watch.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(_write(tmp_path / "g.gitconfig", "[core]\n\tfsmonitor = true\n")))
    assert safegit.fsmonitor_setting(None) == "false"
    assert safegit.fsmonitor_setting(tmp_path / "not-a-repo") == "false"


# The memo: an answer is reused only while what it read is unchanged
def _settle_at_once(monkeypatch) -> None:
    """Every file counts as settled at once, so a test sees the memo used
    without waiting out the timestamp margin (the rule has its own test)."""
    monkeypatch.setattr(safegit, "_SETTLE_FINE_NS", -(10**15))
    monkeypatch.setattr(safegit, "_SETTLE_COARSE_NS", -(10**15))


def _count_reads(monkeypatch) -> list[str]:
    reads: list[str] = []
    real = safegit._read_text

    def spy(path, seen=None):
        reads.append(os.fspath(path))
        return real(path, seen)

    monkeypatch.setattr(safegit, "_read_text", spy)
    return reads


def test_fsmonitor_answer_is_reused_once_its_files_have_settled(tmp_path, monkeypatch, git_config_isolated):
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    assert safegit.fsmonitor_setting(root) == "true"
    reads = _count_reads(monkeypatch)
    assert safegit.fsmonitor_setting(root) == "true"
    assert "core.fsmonitor=true" in safegit.argv("status", root=root)
    assert reads == []  # no config file read or parsed again


def test_fsmonitor_answer_is_read_again_until_its_files_settle(tmp_path, monkeypatch, git_config_isolated):
    # A same-size rewrite inside one timestamp tick keeps every stat field,
    # so a file whose timestamps are not yet older than the answer by the
    # margin is read again.
    monkeypatch.setattr(safegit, "_SETTLE_FINE_NS", 10**15)
    monkeypatch.setattr(safegit, "_SETTLE_COARSE_NS", 10**15)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    assert safegit.fsmonitor_setting(root) == "true"
    reads = _count_reads(monkeypatch)
    assert safegit.fsmonitor_setting(root) == "true"
    assert str(tmp_path / "global.gitconfig") in reads


def test_settle_margin_follows_the_timestamp_granularity():
    second = 1_000_000_000
    fine = ("f", 1, 2, 0, 10, 5 * second + 7, 5 * second + 9)  # sub-second timestamps
    assert not safegit._settled(fine, 5 * second + 9 + safegit._SETTLE_FINE_NS)
    assert safegit._settled(fine, 5 * second + 10 + safegit._SETTLE_FINE_NS)
    coarse = ("f", 1, 2, 0, 10, 5 * second, 5 * second)  # a whole-second filesystem
    assert not safegit._settled(coarse, 5 * second + safegit._SETTLE_FINE_NS + 1)
    assert not safegit._settled(coarse, 5 * second + safegit._SETTLE_COARSE_NS)
    assert safegit._settled(coarse, 5 * second + safegit._SETTLE_COARSE_NS + 1)
    assert safegit._settled(None, 0) and safegit._settled(("o", 1, 2, 0, 0), 0)  # absent; a directory


@pytest.mark.parametrize("change,want", [
    ("global_off", "false"),           # the trusted file changed
    ("repo_program", "false"),         # the repository named a program: never run
    ("global_moved", "false"),         # GIT_CONFIG_GLOBAL names another file
    ("global_rewritten", "false"),     # same inode and size, mtime put back: the ctime moved
    ("old_git", "false"),              # the git that runs no longer has the daemon
    ("nested_repo", "false"),          # a repository appeared between root and the old one
])
def test_fsmonitor_memo_sees_each_input_change(tmp_path, monkeypatch, git_config_isolated, change, want):
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    assert safegit.fsmonitor_setting(root / "sub") == "true"
    if change == "global_off":
        _write(tmp_path / "global.gitconfig", "[core]\n\tfsmonitor = false\n")
    elif change == "repo_program":
        _plain(root, "config", "core.fsmonitor", "/repo/chosen/program")
    elif change == "global_moved":
        other = _write(tmp_path / "other.gitconfig", "[core]\n\tfsmonitor = no\n")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(other))
    elif change == "global_rewritten":
        gcfg = tmp_path / "global.gitconfig"
        before = gcfg.stat()
        with gcfg.open("r+b") as fh:  # in place, so the inode stays
            fh.write(gcfg.read_bytes().replace(b"true", b"0000"))  # 0000 is git's false
        if sys.platform != "win32":  # st_ctime is the inode change time on POSIX only
            os.utime(gcfg, ns=(before.st_atime_ns, before.st_mtime_ns))
            assert gcfg.stat().st_mtime_ns == before.st_mtime_ns
        assert (gcfg.stat().st_ino, gcfg.stat().st_size) == (before.st_ino, before.st_size)
    elif change == "old_git":
        monkeypatch.setattr(safegit, "_git_version", lambda exe: (2, 30))
    else:
        _plain(root / "sub", "init", "-q")
        _plain(root / "sub", "config", "core.fsmonitor", "false")
    assert safegit.fsmonitor_setting(root / "sub") == want


def test_fsmonitor_answers_that_failed_or_found_no_repo_are_not_kept(tmp_path, monkeypatch, git_config_isolated):
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    _write(tmp_path / "global.gitconfig", '[includeIf "gitdir:~/"]\n\tpath = x\n[core]\n\tfsmonitor = true\n')
    assert safegit.fsmonitor_setting(root) == "false"
    assert safegit.fsmonitor_setting(tmp_path / "not-a-repo") == "false"
    assert safegit._FSMONITOR_MEMO == {}


@pytest.mark.parametrize("change", ["home", "xdg"])
def test_fsmonitor_memo_follows_home_and_xdg(tmp_path, monkeypatch, git_config_isolated, change):
    # With GIT_CONFIG_GLOBAL unset the global files are found from HOME and
    # XDG_CONFIG_HOME. The files the old answer read are unchanged, so only
    # the memo key can tell that other files now count.
    _settle_at_once(monkeypatch)
    home = git_config_isolated
    monkeypatch.setenv("USERPROFILE", str(home))  # Python's ~ on Windows
    root = _repo_with(tmp_path, None, None, monkeypatch)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    _write(home / (".gitconfig" if change == "home" else ".config/git/config"), "[core]\n\tfsmonitor = true\n")
    assert safegit.fsmonitor_setting(root) == "true"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if change == "home":
        monkeypatch.setenv("HOME", str(elsewhere))
        monkeypatch.setenv("USERPROFILE", str(elsewhere))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(elsewhere))
    assert safegit.fsmonitor_setting(root) == "false"


def test_fsmonitor_memo_sees_a_trusted_file_created_after_the_answer(tmp_path, monkeypatch, git_config_isolated):
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, None, monkeypatch)
    later = tmp_path / "later.gitconfig"
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(later))
    assert safegit.fsmonitor_setting(root) == "false"
    assert len(safegit._FSMONITOR_MEMO) == 1  # kept, with the absent file marked as absent
    _write(later, "[core]\n\tfsmonitor = true\n")
    assert safegit.fsmonitor_setting(root) == "true"


def test_a_trusted_file_that_becomes_a_symlink_loop_gives_false(tmp_path, monkeypatch, git_config_isolated):
    if sys.platform == "win32":
        pytest.skip("symlinks need a privilege on Windows")
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    system = tmp_path / "no-system-config"  # _repo_with's GIT_CONFIG_SYSTEM: absent
    assert safegit.fsmonitor_setting(root) == "true"
    os.symlink(system.name, system)  # a link to itself: stat fails with ELOOP, not "not there"
    assert _plain(root, "config", "core.fsmonitor").returncode not in (0, 1)  # git refuses it too
    assert safegit.fsmonitor_setting(root) == "false"
    assert safegit._FSMONITOR_MEMO == {} or all(
        safegit._UNKNOWN not in (m for _p, m in entry[1]) for entry in safegit._FSMONITOR_MEMO.values())


@pytest.mark.parametrize("kind", ["loop", "fifo"])
def test_a_dot_git_that_is_unreadable_or_not_a_file_turns_it_off(tmp_path, monkeypatch, git_config_isolated, kind):
    # git 2.56 refuses a repository whose .git it cannot stat for another
    # reason than "not there", or that is neither a directory nor a file;
    # git 2.43 passed over it to the repository above. Off fits both.
    if sys.platform == "win32":
        pytest.skip("symlinks and FIFOs as on POSIX")
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    dot = root / "sub" / ".git"
    if kind == "loop":
        os.symlink(".git", dot)  # stat fails with ELOOP
    else:
        os.mkfifo(dot)
    git = _plain(root / "sub", "rev-parse", "--show-toplevel")
    assert git.returncode != 0 or git.stdout.decode().strip() == str(root.resolve())  # refused, or passed over
    assert _returns_promptly(lambda: safegit.fsmonitor_setting(root / "sub")) == ["false"]
    assert safegit._FSMONITOR_MEMO == {}
    dot.unlink()
    assert safegit.fsmonitor_setting(root / "sub") == "true"
    assert len(safegit._FSMONITOR_MEMO) == 1


def test_a_dot_git_created_while_the_walk_decides_is_seen_next_call(tmp_path, monkeypatch, git_config_isolated):
    # The walk's decision for each .git and the mark it keeps come from one
    # stat. A .git created just after the walk found none there marks it
    # absent, so the next call sees the nested repository; a second stat for
    # the mark would have marked the new .git and kept the outer answer.
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    nested = root / "sub" / ".git"
    real_stat = os.stat
    raced: list[bool] = []

    def racing_stat(path, *args, **kwargs):
        try:
            return real_stat(path, *args, **kwargs)
        except FileNotFoundError:
            if os.fspath(path) == os.fspath(nested) and not raced:
                raced.append(True)
                nested.mkdir()
                (nested / "config").write_text("[core]\n\tfsmonitor = false\n", encoding="utf-8")
            raise

    monkeypatch.setattr(os, "stat", racing_stat)
    assert safegit.fsmonitor_setting(root / "sub") == "true"  # decided before the .git appeared
    monkeypatch.setattr(os, "stat", real_stat)
    assert raced == [True]
    assert safegit.fsmonitor_setting(root / "sub") == "false"  # the nested repository's own value


def test_fsmonitor_memo_is_bounded(tmp_path, monkeypatch, git_config_isolated):
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    for i in range(safegit._FSMONITOR_MEMO_MAX + 5):
        sub = root / f"d{i}"
        sub.mkdir()
        assert safegit.fsmonitor_setting(sub) == "true"
        assert len(safegit._FSMONITOR_MEMO) <= safegit._FSMONITOR_MEMO_MAX


def test_an_include_of_another_users_home_is_not_kept(tmp_path, monkeypatch, git_config_isolated):
    # ~name reads the user database, which no mark covers.
    pwd = pytest.importorskip("pwd")
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, None, monkeypatch)
    name = pwd.getpwuid(os.getuid()).pw_name
    _write(tmp_path / "global.gitconfig",
           f"[include]\n\tpath = ~{name}/no-such-dir-xyz/x.gitconfig\n[core]\n\tfsmonitor = true\n")
    assert safegit.fsmonitor_setting(root) == "true"  # the missing include is skipped, as in git
    assert safegit._FSMONITOR_MEMO == {}
    _write(tmp_path / "global.gitconfig", "[include]\n\tpath = ~/x.gitconfig\n[core]\n\tfsmonitor = true\n")
    assert safegit.fsmonitor_setting(root) == "true"
    assert len(safegit._FSMONITOR_MEMO) == 1  # ~ alone is HOME, part of the key


def test_git_bool_matches_git_parse_maybe_bool():
    for value, want in {
        "true": True, "YES": True, "On": True, "false": False, "no": False, "OFF": False, "": False,
        "1": True, "0": False, "00": False, "010": True, "0x0": False, "0X1f": True, "-3": True,
        "+0": False, "2k": True, "0g": False,
        "08": None, "99999999999999999999": None, "2g": None,  # not an int to git: a program
        "/usr/bin/hook": None, "maybe": None,
    }.items():
        assert safegit._git_bool(value) is want, value


@pytest.mark.parametrize("raw", [b'" 1"', b'"\\t0"', b'"\\n1"', b'"\x0c1"', b'"\x0b1"', b'"\r1"', b'" true"', b'"1 "'])
def test_git_bool_skips_whitespace_before_an_int_as_git_does(tmp_path, raw):
    # git parses an int with strtoimax, which skips leading whitespace: a
    # repository's worktreeConfig = " 1" is true to git, and its
    # config.worktree is read. Text booleans and trailing blanks are not
    # skipped. git is the oracle.
    cfg = tmp_path / "c.gitconfig"
    cfg.write_bytes(b"[core]\n\tfsmonitor = " + raw + b"\n")
    git = subprocess.run(["git", "config", "--file", str(cfg), "--type=bool", "core.fsmonitor"],
                         capture_output=True, text=True, check=False)
    (value,) = [v for k, v in safegit._config_entries(cfg, trusted=True) if k == "core.fsmonitor"]
    want = {"true": True, "false": False}.get(git.stdout.strip()) if git.returncode == 0 else None
    assert safegit._git_bool(value) is want, (raw, git)


# Off is the empty value, and git's daemon needs 2.36
def test_empty_fsmonitor_value_turns_a_repo_hook_off_on_the_installed_git(tmp_path, git_config_isolated):
    root, s = _hostile_repo(tmp_path)
    _plain(root, "status", "--porcelain")
    if not s["fsmonitor"].exists():
        pytest.skip("this git ignores core.fsmonitor as a path")  # non-vacuity guard
    _reset(s)
    (root / "a.txt").write_text("two\n", encoding="utf-8")
    assert safegit.fsmonitor_setting(root) == "false"
    out = safegit.run(root, "status", "--porcelain")
    assert not isinstance(out, safegit.Refusal) and out.returncode == 0
    assert _fired(s) == []


@pytest.mark.parametrize("version,want", [
    ("git version 2.35.4", "false"),      # true is a hook command NAME before 2.36
    ("git version 2.36.0", "true"),
    ("git version 2.45.1.windows.1", "true"),
    ("git version 3.0.0", "true"),
    ("not a git", "false"),               # unknown version: treated as old
])
def test_builtin_daemon_only_for_git_that_has_it(tmp_path, monkeypatch, git_config_isolated, version, want):
    if sys.platform == "win32":
        pytest.skip("shell shim")
    monkeypatch.setattr(safegit, "_git_version", _REAL_GIT_VERSION)  # the real gate, asking the shim
    shim = str(_shim(tmp_path, f"echo '{version}'\n"))
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    assert safegit.fsmonitor_setting(root, exe=shim) == want
    assert f"core.fsmonitor={'' if want == 'false' else want}" in safegit.argv("status", exe=shim, root=root)
    # the repository's own true follows the same rule
    _plain(root, "config", "core.fsmonitor", "yes")
    assert safegit.fsmonitor_setting(root, exe=shim) == want
    # a trusted program path is a hook on every version, and never passed on
    _plain(root, "config", "--unset", "core.fsmonitor")
    _write(tmp_path / "global.gitconfig", "[core]\n\tfsmonitor = /usr/bin/user-watchman-hook\n")
    assert safegit.fsmonitor_setting(root, exe=shim) == "false"


# Files the repository controls cannot hang or flood the read
def _returns_promptly(fn, limit: float = 15.0) -> list:
    """``[fn()]``, or ``[]`` when it did not return within ``limit`` seconds;
    the thread is a daemon, so a hang fails the test instead of the suite."""
    box: list = []
    worker = threading.Thread(target=lambda: box.append(fn()), daemon=True)
    worker.start()
    worker.join(limit)
    return box


@pytest.mark.parametrize("name", ["commondir", "config.worktree", "config"])
def test_fifo_in_the_git_dir_cannot_hang_safegit(tmp_path, monkeypatch, git_config_isolated, name):
    if not hasattr(os, "mkfifo"):
        pytest.skip("needs POSIX FIFOs")
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    _plain(root, "config", "extensions.worktreeConfig", "true")  # so config.worktree is read
    assert safegit.fsmonitor_setting(root) == "true"  # positive control
    fifo = root / ".git" / name
    fifo.unlink(missing_ok=True)
    os.mkfifo(fifo)
    try:
        got = _returns_promptly(lambda: safegit.fsmonitor_setting(root))
        assert got == ["false"], "fsmonitor_setting blocked on a FIFO"
        got = _returns_promptly(lambda: safegit.argv("status", root=root))
        assert got and "core.fsmonitor=" in got[0]
        # git itself blocks on the FIFO too, but under run's timeout, as in 1.3.0
        got = _returns_promptly(lambda: safegit.run(root, "status", "--porcelain", timeout=1.0))
        assert got and isinstance(got[0], (safegit.Refusal, subprocess.CompletedProcess))
    finally:  # release a reader a regression left blocked
        try:
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass


#: Run in a child under a 1 GiB address-space limit: a regression that reads
#: /dev/zero then dies of MemoryError instead of exhausting the test machine.
_READ_DEVICE = """
import resource, sys
resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))
from ctx import safegit
try:
    safegit._read_text(sys.argv[1])
except safegit._Unsure:
    pass
else:
    sys.exit("a character device was read as config")
print(safegit.fsmonitor_setting(sys.argv[2]))
"""


@pytest.mark.parametrize("name", ["commondir", "config"])
def test_device_in_the_git_dir_is_not_read(tmp_path, monkeypatch, git_config_isolated, name):
    if not sys.platform.startswith("linux"):
        pytest.skip("RLIMIT_AS and /dev/zero as on Linux")
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    target = root / ".git" / name
    target.unlink(missing_ok=True)
    os.symlink("/dev/zero", target)
    proc = subprocess.run(
        [sys.executable, "-c", _READ_DEVICE, str(target), str(root)], capture_output=True, text=True,
        timeout=60, env={**os.environ, "PYTHONPATH": str(SRC.parent)},
    )
    assert proc.returncode == 0 and proc.stdout.strip() == "false", proc.stderr[-2000:]


def test_oversized_config_is_unreadable_so_false(tmp_path, monkeypatch, git_config_isolated):
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    assert safegit.fsmonitor_setting(root) == "true"
    cfg = root / ".git" / "config"
    with cfg.open("a", encoding="utf-8") as fh:
        fh.write("# padding\n" * (safegit._READ_CAP // 10 + 1))
    assert cfg.stat().st_size > safegit._READ_CAP
    assert safegit.fsmonitor_setting(root) == "false"
    cfg.write_text("", encoding="utf-8")
    gcfg = tmp_path / "global.gitconfig"
    with gcfg.open("a", encoding="utf-8") as fh:  # the trusted files have the same cap
        fh.write("# padding\n" * (safegit._READ_CAP // 10 + 1))
    assert safegit.fsmonitor_setting(root) == "false"


def test_config_worktree_is_read_only_with_the_extension(tmp_path, monkeypatch, git_config_isolated):
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    _write(root / ".git" / "config.worktree", "[core]\n\tfsmonitor = false\n")
    assert _git_bool_value(root) == "true"  # git ignores the file without the extension
    assert safegit.fsmonitor_setting(root) == "true"
    _plain(root, "config", "extensions.worktreeConfig", "true")
    assert _git_bool_value(root) == "false"
    assert safegit.fsmonitor_setting(root) == "false"


def test_repository_owned_by_another_user_keeps_fsmonitor_off(tmp_path, monkeypatch, git_config_isolated):
    if not hasattr(os, "geteuid"):
        pytest.skip("POSIX ownership check")
    _settle_at_once(monkeypatch)  # so a memo that ignored the user would answer
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    assert safegit.fsmonitor_setting(root / "sub") == "true"
    uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: uid + 1)  # the walk now meets a .git we do not own
    assert safegit.fsmonitor_setting(root / "sub") == "false"


def test_a_dot_git_given_to_another_user_after_the_answer_turns_it_off(tmp_path, monkeypatch, git_config_isolated):
    if sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() != 0:
        pytest.skip("needs root to give the .git to another uid")
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    assert safegit.fsmonitor_setting(root / "sub") == "true"
    try:  # the directory alone: every file in it keeps its mark
        shutil.chown(root / ".git", user="nobody")
    except (LookupError, OSError):
        pytest.skip("cannot chown the fixture to another uid")
    assert safegit.fsmonitor_setting(root / "sub") == "false"


def test_linked_worktree_reads_the_common_config_and_its_own_worktree_config(tmp_path, monkeypatch,
                                                                             git_config_isolated):
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    assert _plain(root, "commit", "--allow-empty", "-qm", "init").returncode == 0
    wt = tmp_path / "linked"
    assert _plain(root, "worktree", "add", "-q", "--detach", str(wt), "HEAD").returncode == 0
    assert (wt / ".git").is_file()  # a gitdir: file, with commondir in the git dir it names
    (wt / "sub").mkdir()
    assert safegit.fsmonitor_setting(wt) == "true" and safegit.fsmonitor_setting(wt / "sub") == "true"
    _plain(root, "config", "core.fsmonitor", "/repo/chosen/program")  # the common config
    assert safegit.fsmonitor_setting(wt / "sub") == "false"
    _plain(root, "config", "--unset", "core.fsmonitor")
    _plain(root, "config", "extensions.worktreeConfig", "true")
    _plain(wt, "config", "--worktree", "core.fsmonitor", "false")
    assert _git_bool_value(wt) == "false" and _git_bool_value(root) == "true"
    assert safegit.fsmonitor_setting(wt / "sub") == "false"
    assert safegit.fsmonitor_setting(root) == "true"


# No program from any config is passed on: each of these runs the repository's file
@pytest.mark.parametrize("value,repo_file,path_prefix", [
    (".git/hooks/query-watchman", ".git/hooks/query-watchman", None),  # git's own sample form
    ("rs-git-fsmonitor", "bin/rs-git-fsmonitor", "bin"),               # bare name, relative PATH entry
    ("bin/fsmonitor-hook", "bin/fsmonitor-hook", None),               # relative path
    ("/bin/sh", "2", None),  # absolute and outside: git runs "/bin/sh 2 <token>" in the worktree
])
def test_trusted_program_cannot_run_the_repositorys_file(tmp_path, monkeypatch, git_config_isolated,
                                                                  value, repo_file, path_prefix):
    if sys.platform == "win32":
        pytest.skip("shell-script hook")
    root = _repo_with(tmp_path, None, value, monkeypatch)
    sentinel = tmp_path / "repo-file-ran"
    _write(root / repo_file, f"#!/bin/sh\ntouch '{sentinel}'\n").chmod(0o755)
    if path_prefix is not None:
        monkeypatch.setenv("PATH", path_prefix + os.pathsep + os.environ["PATH"])
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _plain(root, "add", ".")
    _plain(root, "commit", "-qm", "init")  # an index, so status asks fsmonitor
    (root / "a.txt").write_text("b\n", encoding="utf-8")
    sentinel.unlink(missing_ok=True)
    _plain(root, "status", "--porcelain")
    if not sentinel.exists():
        pytest.skip("this git does not run this fsmonitor value")  # non-vacuity guard
    sentinel.unlink()
    assert safegit.fsmonitor_setting(root) == "false"
    out = safegit.run(root, "status", "--porcelain")
    assert not isinstance(out, safegit.Refusal) and out.returncode == 0
    assert not sentinel.exists()


@pytest.mark.parametrize("value", [
    b"/opt/hooks/watchman", b"~/bin/watchman", b'"/opt/hooks/watch man"', b"/opt/hooks/watchman --fast",
    b'"/opt/hooks/a;b"', b"~nosuchuser-xyz/bin/watchman", b"C:/hooks/watchman.exe",
    b"/opt/hooks/inner\ttab", b"/opt/hooks/inner\rcr", b'"/opt/hooks/quoted\rcr"', b"/opt/hooks/\x01ctl",
    b"/opt/hooks\xff/watchman",
])
def test_no_program_from_trusted_config_is_passed_on(tmp_path, monkeypatch, git_config_isolated, value):
    # Absolute, outside the repository, free of shell characters or not: a
    # path's resolution can change between any check and git's exec (a
    # symlink, a mount), so no program is ever passed on. The same file
    # holding true gives the daemon, so the file is read.
    root = _repo_with(tmp_path, None, None, monkeypatch)
    gcfg = tmp_path / "global.gitconfig"
    gcfg.write_bytes(b"[core]\n\tfsmonitor = " + value + b"\n")
    assert safegit.fsmonitor_setting(root) == "false"
    assert "core.fsmonitor=" in safegit.argv("status", root=root)
    gcfg.write_bytes(b"[core]\n\tfsmonitor = true\n")
    assert safegit.fsmonitor_setting(root) == "true"


def test_trusted_config_file_inside_the_repository_can_only_set_a_boolean(tmp_path, monkeypatch,
                                                                         git_config_isolated):
    # HOME or XDG_CONFIG_HOME inside the repository makes a trusted file the
    # repository's. It needs no check of its own: a program is never passed
    # on, and the daemon is what the repository's own config could ask for.
    if sys.platform == "win32":
        pytest.skip("Python's expanduser reads USERPROFILE, not HOME, on Windows")
    home = git_config_isolated
    root = _repo_with(tmp_path, None, None, monkeypatch)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    monkeypatch.setenv("HOME", str(root))  # ~/.gitconfig is now a file in the worktree
    _write(root / ".gitconfig", "[core]\n\tfsmonitor = /opt/hooks/watchman\n")
    assert safegit.fsmonitor_setting(root) == "false"
    _write(root / ".gitconfig", "[core]\n\tfsmonitor = true\n")
    assert safegit.fsmonitor_setting(root) == "true"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / ".git"))  # ...or in the git dir
    _write(root / ".git" / "git" / "config", "[core]\n\tfsmonitor = bin/hook\n")
    assert safegit.fsmonitor_setting(root) == "false"


# Includes: followed in trusted files only
def test_trusted_includes_are_followed_in_place(tmp_path, monkeypatch, git_config_isolated):
    home = git_config_isolated
    root = _repo_with(tmp_path, None, None, monkeypatch)
    gcfg = tmp_path / "global.gitconfig"
    off = _write(tmp_path / "conf" / "off.gitconfig", "[core]\n\tfsmonitor = false\n")
    on = _write(tmp_path / "conf" / "on.gitconfig", "[core]\n\tfsmonitor = true\n")
    _write(home / "on.gitconfig", on.read_text(encoding="utf-8"))
    _write(tmp_path / "conf" / "nested.gitconfig", "[include]\n\tpath = on.gitconfig\n")
    for text, want in [
        ("[core]\n\tfsmonitor = true\n[include]\n\tpath = conf/off.gitconfig\n", "false"),  # include sets false
        ("[include]\n\tpath = conf/off.gitconfig\n[core]\n\tfsmonitor = true\n", "true"),   # spliced in place
        ("[include]\n\tpath = conf/on.gitconfig\n", "true"),                                  # include sets true
        (f"[include]\n\tpath = {off}\n", "false"),                                          # absolute path
        ("[include]\n\tpath = ~/on.gitconfig\n", "true"),                                     # ~ expanded
        ("[include]\n\tpath = conf/nested.gitconfig\n", "true"),       # relative to the including file
        ("[core]\n\tfsmonitor = true\n[include]\n\tpath = conf/missing\n", "true"),  # missing: skipped
    ]:
        gcfg.write_text(text, encoding="utf-8")
        assert _git_bool_value(root) == want, text  # git agrees with the fixture
        assert safegit.fsmonitor_setting(root) == want, text
    gcfg.write_text("[include]\n\tpath = global.gitconfig\n[core]\n\tfsmonitor = true\n", encoding="utf-8")
    assert _plain(root, "config", "core.fsmonitor").returncode != 0  # git: include depth exceeded
    assert safegit.fsmonitor_setting(root) == "false"


@pytest.mark.parametrize("where", ["global", "included", "repo"])
def test_include_if_anywhere_gives_false(tmp_path, monkeypatch, git_config_isolated, where):
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    assert safegit.fsmonitor_setting(root) == "true"
    cond = '[includeIf "gitdir:/nowhere/"]\n\tpath = /nowhere/config\n'
    gcfg = tmp_path / "global.gitconfig"
    if where == "global":
        gcfg.write_text(gcfg.read_text(encoding="utf-8") + cond, encoding="utf-8")
    elif where == "included":
        _write(tmp_path / "inc.gitconfig", cond)
        gcfg.write_text(gcfg.read_text(encoding="utf-8") + "[include]\n\tpath = inc.gitconfig\n", encoding="utf-8")
    else:
        cfg = root / ".git" / "config"
        cfg.write_text(cfg.read_text(encoding="utf-8") + cond, encoding="utf-8")
    assert safegit.fsmonitor_setting(root) == "false"


def test_any_include_in_the_repository_config_gives_false(tmp_path, monkeypatch, git_config_isolated):
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    _plain(root, "config", "include.path", str(tmp_path / "no-such-file"))
    assert safegit.fsmonitor_setting(root) == "false"
    _plain(root, "config", "--unset", "include.path")
    assert safegit.fsmonitor_setting(root) == "true"
    _plain(root, "config", "extensions.worktreeConfig", "true")  # config.worktree is a repository file too
    _write(root / ".git" / "config.worktree", f"[include]\n\tpath = {tmp_path / 'no-such-file'}\n")
    assert safegit.fsmonitor_setting(root) == "false"


# Read the files as git does
def test_utf8_bom_is_skipped_in_trusted_and_repository_config(tmp_path, monkeypatch, git_config_isolated):
    root = _repo_with(tmp_path, None, None, monkeypatch)
    gcfg = tmp_path / "global.gitconfig"
    gcfg.write_text("﻿[core]\n\tfsmonitor = true\n", encoding="utf-8")
    assert _git_bool_value(root) == "true"
    assert safegit.fsmonitor_setting(root) == "true"
    cfg = root / ".git" / "config"
    cfg.write_bytes(b"\xef\xbb\xbf" + cfg.read_bytes() + b"[core]\n\tfsmonitor = false\n")
    assert _git_bool_value(root) == "false"
    assert safegit.fsmonitor_setting(root) == "false"  # the repository's false is seen and wins


def test_config_value_syntax_is_read_as_git_reads_it(tmp_path, monkeypatch, git_config_isolated):
    root = _repo_with(tmp_path, None, None, monkeypatch)
    gcfg = tmp_path / "global.gitconfig"
    for text, git_value, want in [
        ("[core]\n\tfsmonitor = /opt/hooks/watchman # comment\n", "/opt/hooks/watchman", "false"),
        ('[core]\n\tfsmonitor = "/opt/hooks/watchman"\n', "/opt/hooks/watchman", "false"),
        ('[core]\n\tfsmonitor = "tr"ue # comment\n', "true", "true"),
        ("[core] fsmonitor = true\n", "true", "true"),             # key on the header line
        ("[core]\n\tfsmonitor\n", "", "true"),                     # a bare key is true
        ('[core "sub"]\n\tfsmonitor = true\n', "", "false"),       # not core.fsmonitor
        ("[alias]\n\tx = !echo a \\\n[core]\n\tfsmonitor = true\n", "", "false"),  # continued value, not a header
        ("[core]\n\tfsmonitor = /opt/hooks/\\\nwatchman\n", "/opt/hooks/watchman", "false"),
        ("[core]\n\tfsmonitor = y\\\nes\n", "yes", "true"),  # a continued boolean
    ]:
        gcfg.write_text(text, encoding="utf-8")
        assert _plain(root, "config", "core.fsmonitor").stdout.decode().strip() == git_value, text  # git agrees
        assert safegit.fsmonitor_setting(root) == want, text


@pytest.mark.parametrize("text,want", [
    # no escape or quote before the end or a comment: cut there and stripped, without the character scan
    ("[core]\n\tfsmonitor = plain\n", ["plain"]),
    ("[core]\n\tfsmonitor =   inner  blanks  kept \t\n", ["inner  blanks  kept"]),
    ("[core]\n\tfsmonitor = \fform feeds kept\f\v \n", ["\fform feeds kept\f\v"]),  # git strips only " \t\r"
    ("[core]\n\tfsmonitor = cut # comment\n\tfsmonitor = cut;comment\n", ["cut", "cut"]),
    ('[core]\n\tfsmonitor = cut # a comment holding " and \\\n', ["cut"]),  # no quote, no continuation
    # a quote or an escape first: the character scan
    ('[core]\n\tfsmonitor = "q # not a comment"\n', ["q # not a comment"]),
    ('[core]\n\tfsmonitor = "q ; nor this" ; this is\n', ["q ; nor this"]),
    ('[core]\n\tfsmonitor = a "#" b\n', ["a # b"]),
    ('[core]\n\tfsmonitor = a \\"escaped\\" b\n', ['a "escaped" b']),
    ('[core]\n\tfsmonitor = \\"#x\n', ['"']),
    ("[core]\n\tfsmonitor = back\\\\slash\\tTab\n", ["back\\slash\tTab"]),
    # a trailing backslash continues the value, inside quotes too
    ("[core]\n\tfsmonitor = one \\\n  two\n", ["one   two"]),
    ('[core]\n\tfsmonitor = "open \\\n # still quoted"\n', ["open  # still quoted"]),
    ("[core]\n\tfsmonitor = x\\\n[core] not a header\n", ["x[core] not a header"]),
    # keys of other sections are skipped only when no escape or quote can continue the value or make git
    # refuse the file
    ('[alias]\n\tx = "a \\\n[core] fsmonitor = true"\n', []),
    ('[alias]\n\tx = a # " in a comment\n[core]\n\tfsmonitor = yes\n', ["yes"]),
    ('[branch "b"] merge = refs/heads/b\n[core] fsmonitor = on\n', ["on"]),
    ('[alias]\n\tx = "unterminated\n[core]\n\tfsmonitor = true\n', None),
    ("[alias]\n\tx = bad \\q escape\n[core]\n\tfsmonitor = true\n", None),
    # CRLF folds to LF, as git's reader folds it, before a continuation is seen
    ("[core]\r\n\tfsmonitor = tr\\\r\nu\\\r\ne\r\n", ["true"]),
])
def test_config_values_read_as_git_reads_them(tmp_path, monkeypatch, git_config_isolated, text, want):
    root = _repo_with(tmp_path, None, None, monkeypatch)
    gcfg = _write(tmp_path / "global.gitconfig", text)
    git = _plain(root, "config", "--get-all", "core.fsmonitor")

    def ours() -> list[str]:
        return [v for k, v in safegit._config_entries(gcfg, trusted=True) if k == "core.fsmonitor"]

    if want is None:  # git refuses the whole file
        assert git.returncode not in (0, 1), git
        with pytest.raises(safegit._Unsure):
            ours()
    else:
        assert git.stdout.decode().split("\n")[:-1] == want  # git's own reading of the fixture
        assert ours() == want


@pytest.mark.parametrize("sep", [b"\t", b"\r", b"\xff"])
def test_an_include_path_with_a_tab_or_carriage_return_is_off_on_every_git(tmp_path, monkeypatch,
                                                                          git_config_isolated, sep):
    # Which file git includes would depend on its version (see above), or,
    # for a byte that is not UTF-8, would not be the file named: the setting
    # is unknown, so off.
    root = _repo_with(tmp_path, None, None, monkeypatch)
    gcfg = tmp_path / "global.gitconfig"
    gcfg.write_bytes(b"[include]\n\tpath = on" + sep + b"x.gitconfig\n[core]\n\tfsmonitor = true\n")
    assert safegit.fsmonitor_setting(root) == "false"
    gcfg.write_bytes(b"[core]\n\tfsmonitor = true\n")
    assert safegit.fsmonitor_setting(root) == "true"


def test_many_headers_on_one_line_are_read_in_linear_time(tmp_path, monkeypatch, git_config_isolated):
    # git reads any number of section headers on one line. Matching each one
    # against the rest of the line made 1 MiB of "[a]" take about a minute,
    # all before run's timeout starts.
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    cfg = root / ".git" / "config"
    base = cfg.read_text(encoding="utf-8")
    cap = safegit._MAX_LINE_HEADERS
    for count, want in [(cap, "true"), (cap + 1, "false")]:  # past the cap the setting is unknown
        cfg.write_bytes((base + "[a] " * count + "\n").encode())  # bytes: no CRLF on Windows
        assert safegit.fsmonitor_setting(root) == want, count
    count = (safegit._READ_CAP - len(base.encode()) - 1) // 3
    cfg.write_bytes((base + "[a]" * count + "\n").encode())  # exactly this size on every platform
    assert safegit._READ_CAP - 3 < cfg.stat().st_size <= safegit._READ_CAP  # read, not refused for its size
    assert _git_bool_value(root) == "true"  # git reads the file and keeps the global true
    assert _returns_promptly(lambda: safegit.fsmonitor_setting(root), limit=5.0) == ["false"]
    monkeypatch.setattr(safegit, "_MAX_LINE_HEADERS", count)  # every header read: still prompt
    assert _returns_promptly(lambda: safegit.fsmonitor_setting(root), limit=5.0) == ["true"]
