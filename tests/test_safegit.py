"""Gate for ctx.safegit: every git the sidecar runs on a repository it did not
write is hardened (no config-named programs, no inherited GIT_* steering)."""
from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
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
    assert "core.fsmonitor=false" in status and f"core.hooksPath={os.devnull}" in status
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
def _repo_with(tmp_path: Path, local: str | None, global_value: str | None, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _plain(root, "init", "-q")
    if local is not None:
        _plain(root, "config", "core.fsmonitor", local)
    gcfg = tmp_path / "global.gitconfig"
    gcfg.write_text(f"[core]\n\tfsmonitor = {global_value}\n" if global_value is not None else "",
                    encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gcfg))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "no-system-config"))
    return root


@pytest.mark.parametrize("local,global_value,want", [
    (None, None, "false"),                       # nothing configured: off, as before
    ("true", None, "true"),                      # the repo asked for git's own daemon
    (None, "true", "true"),                      # the user asked for it globally
    ("/repo/chosen/program", None, "false"),     # a repo-named program never runs
    ("/repo/chosen/program", "true", "false"),   # ...even over a trusted setting
    (None, "/usr/bin/user-watchman-hook", "/usr/bin/user-watchman-hook"),  # user's own program
    ("false", "true", "false"),                  # the repo turned it off
])
def test_fsmonitor_setting_keeps_only_what_cannot_run_a_repo_program(tmp_path, monkeypatch, local,
                                                                     global_value, want):
    root = _repo_with(tmp_path, local, global_value, monkeypatch)
    assert safegit.fsmonitor_setting(root) == want
    assert safegit.fsmonitor_setting(root / "sub" if (root / "sub").exists() else root) == want
    out = safegit.argv("status", root=root)
    assert f"core.fsmonitor={want}" in out and out.count("-c") == len(safegit.PRELUDE) // 2 - 1


def test_fsmonitor_setting_is_false_outside_a_repo_and_without_a_root(tmp_path):
    assert safegit.fsmonitor_setting(None) == "false"
    assert safegit.fsmonitor_setting(tmp_path / "not-a-repo") == "false"
