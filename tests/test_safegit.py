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
        "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "/evil", "GIT_ALLOW_PROTOCOL": "file:ext",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("HOME", "/home/someone")
    monkeypatch.setenv("PATH", os.pathsep.join(["/usr/bin", "", ".", "bin", "/bin"]))
    out = safegit.env()
    assert out["PATH"] == os.pathsep.join(["/usr/bin", "/bin"])  # every git runs in the repository
    assert "GIT_CONFIG_NOSYSTEM" not in out and out["GIT_TERMINAL_PROMPT"] == "0"
    assert out["GIT_OPTIONAL_LOCKS"] == "0" and out["LC_ALL"] == "C" and out["LANG"] == "C"
    # no transport, and every hook event's configured hooks off, through config the env carries
    assert out["GIT_ALLOW_PROTOCOL"] == safegit._NO_TRANSPORT == "ctx/none" and out["GIT_NO_LAZY_FETCH"] == "1"
    count = int(out["GIT_CONFIG_COUNT"])
    pairs = [(out[f"GIT_CONFIG_KEY_{i}"], out[f"GIT_CONFIG_VALUE_{i}"]) for i in range(count)]
    assert pairs == [(f"hook.{e}.enabled", "false") for e in safegit._HOOK_EVENTS]
    kept = {k for k in out if k.startswith("GIT_")}
    config = {f"GIT_CONFIG_{kind}_{i}" for kind in ("KEY", "VALUE") for i in range(count)}
    assert kept == {"GIT_TERMINAL_PROMPT", "GIT_OPTIONAL_LOCKS", "GIT_ALLOW_PROTOCOL", "GIT_NO_LAZY_FETCH",
                    "GIT_CONFIG_COUNT", *config}
    assert "AWS_SECRET" not in out and out["HOME"] == "/home/someone"
    assert safegit.env() == out  # deterministic
    named = safegit.env(("my=hook",))  # a name is a key as written: a -c would split it at "="
    assert named["GIT_CONFIG_COUNT"] == str(count + 1) and named[f"GIT_CONFIG_KEY_{count}"] == "hook.my=hook.enabled"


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
    monkeypatch.setattr(safegit, "_git_version", lambda exe, cwd=None: (2, 43))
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


@pytest.mark.parametrize("sub", sorted(safegit._WORKTREE_BLIND))
def test_a_subcommand_that_never_compares_the_worktree_gets_fsmonitor_off_unasked(
        tmp_path, monkeypatch, git_config_isolated, sub):
    # Off is always safe, and fsmonitor speeds up nothing these do: the
    # setting is not worked out for them, as it is for status.
    root = _repo_with(tmp_path, "true", None, monkeypatch)
    assert safegit.fsmonitor_setting(root) == "true"  # this repository would get the daemon
    asked = []
    real = safegit.fsmonitor_setting
    monkeypatch.setattr(safegit, "fsmonitor_setting", lambda *a, **k: asked.append(a) or real(*a, **k))
    assert "core.fsmonitor=" in safegit.argv(sub, root=root) and asked == []
    # The subcommand is found past global options, not read off either end.
    for call in (("-C", os.fspath(root), sub), ("-c", "x.y=z", "--no-pager", sub, "HEAD")):
        assert "core.fsmonitor=" in safegit.argv(*call, root=root) and asked == []
    assert "core.fsmonitor=" in safegit.argv("-C", os.fspath(root), "--no-pager", root=root) and asked == []
    assert "core.fsmonitor=true" in safegit.argv("-C", os.fspath(root), "status", root=root) and len(asked) == 1


#: Subcommands that compare the worktree with the index, or write it.
_WORKTREE_READERS = frozenset({
    "status", "ls-files", "diff", "diff-files", "diff-index", "describe", "add", "commit", "reset",
    "checkout", "switch", "restore", "stash", "clean", "update-index", "worktree", "grep", "apply",
    "mv", "rm", "merge", "rebase", "cherry-pick", "revert", "pull", "am", "read-tree", "checkout-index",
    "difftool", "sparse-checkout", "submodule",
})


def test_no_subcommand_that_reads_the_worktree_is_called_blind():
    assert not safegit._WORKTREE_BLIND & _WORKTREE_READERS


@pytest.mark.parametrize("sub", ["status", "ls-files", "diff", "diff-files", "diff-index", "describe", "grep"])
def test_a_subcommand_that_compares_the_worktree_still_gets_gits_daemon(
        tmp_path, monkeypatch, git_config_isolated, sub):
    # The gate leaves out only the blind set: every other subcommand gets the
    # setting worked out, wherever it stands among the arguments.
    root = _repo_with(tmp_path, "true", None, monkeypatch)
    asked = []
    real = safegit.fsmonitor_setting
    monkeypatch.setattr(safegit, "fsmonitor_setting", lambda *a, **k: asked.append(a) or real(*a, **k))
    assert "core.fsmonitor=true" in safegit.argv(sub, root=root) and len(asked) == 1
    assert "core.fsmonitor=true" in safegit.argv("-C", os.fspath(root), sub, "--", "x", root=root)
    assert len(asked) == 2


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
        monkeypatch.setattr(safegit, "_git_version", lambda exe, cwd=None: (2, 30))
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
    root = _repo_with(tmp_path, None, None, monkeypatch)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    _write(home / (".gitconfig" if change == "home" else ".config/git/config"), "[core]\n\tfsmonitor = true\n")
    assert safegit.fsmonitor_setting(root) == "true"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if change == "home":
        monkeypatch.setenv("HOME", str(elsewhere))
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
    # the mark would have marked the new .git and kept the outer answer. The
    # outer repository turns it off and the nested one sets nothing, so the
    # second answer, true from the global file, can only come from reading
    # the nested repository, not from a failure.
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, "false", "true", monkeypatch)
    nested = root / "sub" / ".git"
    real_stat = os.stat
    raced: list[bool] = []

    def racing_stat(path, *args, **kwargs):
        try:
            return real_stat(path, *args, **kwargs)
        except FileNotFoundError:
            if os.fspath(path) == os.fspath(nested) and not raced:
                raced.append(True)
                for part in ("objects", "refs"):  # a git dir, as git's is_git_directory asks
                    (nested / part).mkdir(parents=True)
                (nested / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            raise

    monkeypatch.setattr(os, "stat", racing_stat)
    assert safegit.fsmonitor_setting(root / "sub") == "false"  # decided before the .git appeared
    monkeypatch.setattr(os, "stat", real_stat)
    assert raced == [True]
    git = _plain(root / "sub", "rev-parse", "--absolute-git-dir")
    assert git.stdout.decode().strip() == str(nested.resolve())  # git uses the nested repository
    assert safegit.fsmonitor_setting(root / "sub") == "true"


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
    # repository's. What it sets needs no check of its own: a program is
    # never passed on, and the daemon is what the repository's own config
    # could ask for. How much it makes the reader do is capped (below).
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
    for text, git_value, ours, want in [  # ours: the value _config_entries reads last, None for unset
        ("[core]\n\tfsmonitor = /opt/hooks/watchman # comment\n", "/opt/hooks/watchman", "/opt/hooks/watchman",
         "false"),
        ('[core]\n\tfsmonitor = "/opt/hooks/watchman"\n', "/opt/hooks/watchman", "/opt/hooks/watchman", "false"),
        ('[core]\n\tfsmonitor = "tr"ue # comment\n', "true", "true", "true"),
        ("[core] fsmonitor = true\n", "true", "true", "true"),             # key on the header line
        ("[core]\n\tfsmonitor\n", "", "true", "true"),                     # a bare key is true (git prints "")
        ('[core "sub"]\n\tfsmonitor = true\n', "", None, "false"),         # not core.fsmonitor
        ("[alias]\n\tx = !echo a \\\n[core]\n\tfsmonitor = true\n", "", None, "false"),  # continued, not a header
        ("[core]\n\tfsmonitor = /opt/hooks/\\\nwatchman\n", "/opt/hooks/watchman", "/opt/hooks/watchman", "false"),
        ("[core]\n\tfsmonitor = y\\\nes\n", "yes", "yes", "true"),  # a continued boolean
    ]:
        gcfg.write_text(text, encoding="utf-8")
        assert _plain(root, "config", "core.fsmonitor").stdout.decode().strip() == git_value, text  # git agrees
        read = [v for k, v in safegit._config_entries(gcfg, trusted=True) if k == "core.fsmonitor"]
        assert (read[-1] if read else None) == ours, text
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


# ------------------------------------------- (d) other programs a repository can name
def _commit_all(root: Path, message: str = "init") -> None:
    _plain(root, "add", "-A")
    assert _plain(root, "commit", "-qm", message).returncode == 0


_SIGNATURES = {
    # format: (signature's first line, config naming the verifying program, extra config)
    "openpgp": ("-----BEGIN PGP SIGNATURE-----", "gpg.program", {}),
    "x509": ("-----BEGIN SIGNED MESSAGE-----", "gpg.x509.program", {}),
    "ssh": ("-----BEGIN SSH SIGNATURE-----", "gpg.ssh.program", {"gpg.ssh.allowedSignersFile": "signers"}),
}


@pytest.mark.parametrize("trigger", [("log.showSignature", "true"), ("format.pretty", "%h %G?")])
@pytest.mark.parametrize("fmt", sorted(_SIGNATURES))
def test_a_signed_commit_does_not_run_the_repositorys_verifier(tmp_path, monkeypatch, fmt, trigger):
    # log and show verify a signed commit, with the program the repository
    # names, when log.showSignature is on and also, whatever that says, when
    # the repository's format.pretty asks for %G? (or %GS, %GK, ...).
    if sys.platform == "win32":
        pytest.skip("shell-script verifier")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)  # the machine's own gpg.format would pick the verifier
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    first, key, extra = _SIGNATURES[fmt]
    root = tmp_path / "signed"
    root.mkdir()
    _plain(root, "init", "-q")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    (root / "signers").write_text("t@t ssh-ed25519 AAAA\n", encoding="utf-8")
    _commit_all(root)
    tree = _plain(root, "rev-parse", "HEAD^{tree}").stdout.decode().strip()
    parent = _plain(root, "rev-parse", "HEAD").stdout.decode().strip()
    body = (f"tree {tree}\nparent {parent}\nauthor t <t@t> 0 +0000\ncommitter t <t@t> 0 +0000\n"
            f"gpgsig {first}\n \n AAAA\n {first.replace('BEGIN', 'END')}\n\nsigned\n")
    made = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=root, input=body.encode(),
                          capture_output=True, check=True)
    assert _plain(root, "update-ref", "HEAD", made.stdout.decode().strip()).returncode == 0
    sentinel = tmp_path / "verifier-ran"
    verifier = _write(tmp_path / "verify.sh", f"#!/bin/sh\ntouch '{sentinel}'\nexit 1\n")
    verifier.chmod(0o755)
    _plain(root, "config", *trigger)
    _plain(root, "config", key, str(verifier))
    for k, v in extra.items():
        _plain(root, "config", k, v)
    _plain(root, "log", "-1")
    if not sentinel.exists():
        pytest.skip(f"this git does not verify {fmt} signatures here")  # non-vacuity guard
    for args in (("log", "-1"), ("show", "-s", "HEAD"), ("log", "-p", "-1")):
        sentinel.unlink(missing_ok=True)
        out = safegit.run(root, *args)
        assert not isinstance(out, safegit.Refusal) and out.returncode == 0, (args, out)
        assert not sentinel.exists(), args
        if trigger[0] == "log.showSignature":  # not even tried: no verifier error on every log
            assert b"cannot exec" not in out.stderr, (args, out.stderr)


def _partial_clone(tmp_path: Path) -> tuple[Path, Path]:
    """A repository missing one blob, whose promisor remote runs the
    repository's own upload-pack program; returns (repository, sentinel)."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _plain(origin, "init", "-q")
    # git 2.56's commit starts a detached auto-maintenance that holds
    # objects/maintenance.lock, which the copy below could catch half-gone
    _plain(origin, "config", "maintenance.auto", "false")
    _plain(origin, "config", "gc.auto", "0")
    (origin / "a.txt").write_text("secret\n", encoding="utf-8")
    (origin / "b.txt").write_text("other\n", encoding="utf-8")
    _commit_all(origin)
    victim = tmp_path / "victim"
    shutil.copytree(origin, victim)
    sentinel = tmp_path / "transport-ran"
    upload = _write(tmp_path / "upload.sh", f"#!/bin/sh\ntouch '{sentinel}'\nexec git-upload-pack \"$@\"\n")
    upload.chmod(0o755)
    for k, v in [("core.repositoryformatversion", "1"), ("extensions.partialClone", "evil"),
                 ("remote.evil.promisor", "true"), ("remote.evil.url", str(origin)),
                 ("remote.evil.uploadpack", str(upload)), ("protocol.file.allow", "always")]:
        _plain(victim, "config", k, v)
    blob = _plain(victim, "rev-parse", "HEAD:a.txt").stdout.decode().strip()
    (victim / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    return victim, sentinel


@pytest.mark.parametrize("args", [("show", "HEAD:a.txt"), ("log", "-p", "-1"), ("blame", "a.txt"), ("diff", "HEAD")])
def test_a_missing_object_does_not_run_the_repositorys_transport(tmp_path, monkeypatch, args):
    # A partial clone fetches a missing object from its promisor remote, with
    # the transport the repository's config names. GIT_ALLOW_PROTOCOL empty
    # refuses every transport whatever protocol.*.allow the repository sets
    # (here protocol.file.allow=always); GIT_NO_LAZY_FETCH stops the fetch on
    # git 2.45+ and the 2.39.4 to 2.44.1 maintenance releases. Each is
    # checked alone: older git has only the first.
    if sys.platform == "win32":
        pytest.skip("shell-script transport")
    (tmp_path / "plain").mkdir()
    plain_root, sentinel = _partial_clone(tmp_path / "plain")
    if args[0] == "diff":
        (plain_root / "a.txt").write_text("changed\n", encoding="utf-8")
    _plain(plain_root, *args)
    if not sentinel.exists():
        pytest.skip("this git does not fetch the missing object here")  # non-vacuity guard
    real_env = safegit.env
    for drop in (None, "GIT_NO_LAZY_FETCH", "GIT_ALLOW_PROTOCOL"):
        (tmp_path / f"hardened-{drop}").mkdir()
        root, sentinel = _partial_clone(tmp_path / f"hardened-{drop}")
        if args[0] == "diff":
            (root / "a.txt").write_text("changed\n", encoding="utf-8")
        monkeypatch.setattr(safegit, "env", lambda *a, _d=drop: {k: v for k, v in real_env(*a).items() if k != _d})
        out = safegit.run(root, *args)
        assert not isinstance(out, safegit.Refusal), (drop, out)
        assert not sentinel.exists(), drop


def test_hooks_defined_in_config_do_not_run(tmp_path):
    # git 2.54+ runs hooks defined in config (hook.<name>.command for each
    # hook.<name>.event) beside the hooks directory; core.hooksPath does not
    # turn them off. On older git this test skips (non-vacuity guard).
    if sys.platform == "win32":
        pytest.skip("shell-script hook")
    sentinel = tmp_path / "hook-ran"
    hook = _write(tmp_path / "hook.sh", f"#!/bin/sh\necho \"$*\" >> '{sentinel}'\n")
    hook.chmod(0o755)

    def repo(name: str) -> Path:
        root = tmp_path / name
        root.mkdir()
        _plain(root, "init", "-q")
        for f in ("a.txt", "b.txt"):
            (root / f).write_text(f + "\n", encoding="utf-8")
        _commit_all(root)
        for event in ("post-checkout", "reference-transaction", "post-index-change"):
            _plain(root, "config", "--add", "hook.evil.event", event)
        _plain(root, "config", "hook.evil.command", str(hook))
        _plain(root, "config", "hook.Odd=Name.command", str(hook))  # a name a -c could not turn off
        _plain(root, "config", "hook.Odd=Name.event", "post-checkout")
        _plain(root, "config", "hook.post-checkout.enabled", "true")  # trying to turn the event back on
        return root

    plain = repo("plain")
    _plain(plain, "worktree", "add", "-q", "--detach", str(tmp_path / "plain-wt"), "HEAD")
    if not sentinel.exists():
        pytest.skip("this git runs no hook defined in config (git 2.54+)")
    root = repo("hardened")
    wt = tmp_path / "hardened-wt"

    def touch_two(where: Path) -> None:  # stat-dirty, same content: git diff refreshes the index
        for f in ("a.txt", "b.txt"):
            os.utime(where / f, ns=(10**18, 10**18))

    steps = [
        (root, ("worktree", "add", "-q", "--detach", str(wt), "HEAD"), None),
        (wt, ("reset", "-q", "--hard", "HEAD"), lambda w: (w / "a.txt").write_text("x\n", encoding="utf-8")),
        (wt, ("add", "-A"), lambda w: (w / "new.txt").write_text("n\n", encoding="utf-8")),
        (root, ("diff", "HEAD"), touch_two),
    ]
    plain_wt = tmp_path / "plain-wt"
    for where, args, prepare in steps:
        if prepare is not None:  # the same step on plain git, to show it would fire
            prepare(plain_wt if where == wt else plain)
            sentinel.unlink(missing_ok=True)
            _plain(plain_wt if where == wt else plain, *args)
            fired_plain = sentinel.exists()
            assert fired_plain, args  # the step fires the hook on plain git
            prepare(where)
        else:
            fired_plain = True
        sentinel.unlink(missing_ok=True)
        out = safegit.run(where, *args)
        assert not isinstance(out, safegit.Refusal) and out.returncode == 0, (args, out)
        assert not sentinel.exists(), (args, fired_plain, sentinel.read_text() if sentinel.exists() else "")


def test_hooks_defined_in_config_are_turned_off_by_name(tmp_path, monkeypatch):
    # From git 2.54 a hook can be defined in config. The per-event switch of
    # 2.55+ is not enough alone: a repository that gives the event's own name
    # a .command makes hook.<event>.enabled the switch of that one hook. So
    # run asks git for every configured name first, for any subcommand that
    # can fire a hook, on every git from 2.54.
    root = tmp_path / "repo"
    root.mkdir()
    _plain(root, "init", "-q")
    for name in ("evil", "Odd=Name", "dotted.name"):
        _plain(root, "config", f"hook.{name}.event", "post-index-change")
        _plain(root, "config", f"hook.{name}.command", "true")
    _plain(root, "config", "hook.noevent.command", "true")        # no event, but a name git knows
    _plain(root, "config", "hook.post-index-change.command", "true")  # the event switch made a hook's
    _plain(root, "config", "hook.par.parallel", "true")
    with (root / ".git" / "config").open("a", encoding="utf-8") as fh:  # the name "" to git 2.54
        fh.write('[hook ""]\n\tevent = post-index-change\n[hook]\n\tcommand = true\n')
    calls: list[tuple[list[str], dict]] = []
    real = subprocess.run

    def spy(cmd, *a, **k):
        calls.append((list(cmd), dict(k.get("env") or {})))
        return real(cmd, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    named = {"hook.evil.enabled", "hook.Odd=Name.enabled", "hook.dotted.name.enabled", "hook.noevent.enabled",
             "hook.post-index-change.enabled", "hook.par.enabled", "hook..enabled"}
    for version, args, probed in [
        ((2, 54), ("diff", "HEAD"), True),
        ((2, 55), ("diff", "HEAD"), True),
        ((2, 56), ("apply", "--check", "-"), True),
        ((2, 54), ("status", "--porcelain"), False),  # fires no hook (_HOOKLESS)
        ((2, 53), ("diff", "HEAD"), False),           # no hooks defined in config
    ]:
        monkeypatch.setattr(safegit, "_git_version", lambda exe, cwd=None, _v=version: _v)
        calls.clear()
        out = safegit.run(root, *args, input_bytes=b"")
        assert not isinstance(out, safegit.Refusal), out
        assert any("--get-regexp" in cmd for cmd, _env in calls) is probed, (version, args)
        started, env = calls[-1]
        keys = [env[f"GIT_CONFIG_KEY_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))]
        assert (named <= set(keys)) is probed, (version, args, keys)
        assert all(env[f"GIT_CONFIG_VALUE_{i}"] == "false" for i in range(len(keys)))
        assert {f"hook.{e}.enabled" for e in safegit._HOOK_EVENTS} <= set(keys)
        if probed:  # the command the caller starts is the one run starts
            assert safegit.command(root, *args) == (started, env)
    # git's version cannot be told: unknown, unless the subcommand fires no hook
    monkeypatch.setattr(safegit, "_git_version", lambda exe, cwd=None: None)
    assert safegit.run(root, "diff", "HEAD") == safegit.Refusal("hooks_unknown")
    assert not isinstance(safegit.run(root, "status", "--porcelain"), safegit.Refusal)
    # a new worktree's git reads the repository's config under another git
    # dir and branch, where its own conditional include can define more hooks
    monkeypatch.setattr(safegit, "_git_version", lambda exe, cwd=None: (2, 56))
    _plain(root, "config", "includeIf.gitdir:/nowhere/.path", "/nowhere/cfg")
    assert safegit.command(root, "worktree", "add", "--detach", str(tmp_path / "wt")) == safegit.Refusal(
        "hooks_unknown")
    assert not isinstance(safegit.command(root, "diff", "HEAD"), safegit.Refusal)  # read as the command reads it
    _plain(root, "config", "--unset", "includeIf.gitdir:/nowhere/.path")
    global_cfg = _write(tmp_path / "global", "[includeIf \"gitdir:/nowhere/\"]\n\tpath = /nowhere/cfg\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))  # trusted: the user's own
    assert not isinstance(safegit.command(root, "worktree", "add", "--detach", str(tmp_path / "wt")),
                          safegit.Refusal)
    (root / ".git" / "config").write_text("[broken", encoding="utf-8")  # git cannot list the names
    assert safegit.run(root, "diff", "HEAD") == safegit.Refusal("hooks_unknown")


def test_git_is_never_found_through_a_relative_path(tmp_path, monkeypatch):
    # run starts git with the repository as its working directory, so a
    # relative git path would name the repository's own file.
    fake = _write(tmp_path / "bin" / "git", "#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    path = os.pathsep.join(["bin", "", os.environ.get("PATH", "")])
    assert shutil.which("git", path=path) == os.path.join("bin", "git")  # what a plain lookup finds
    monkeypatch.setenv("PATH", path)
    exe = safegit.git_exe()
    assert exe is not None and os.path.isabs(exe) and Path(exe).resolve() != fake.resolve()
    monkeypatch.setenv("CTX_GIT", os.path.join("bin", "git"))
    assert safegit.git_exe() == str(fake)  # the file meant, named absolutely


# --------------------------------------- (e) the repository and files git would find
def _git_at(case: Path, ceiling: Path, *args: str) -> subprocess.CompletedProcess:
    """git from ``case``, looking no higher than just below ``ceiling``, for the oracle."""
    return subprocess.run(["git", *args], cwd=case, capture_output=True, check=False,
                          env={**os.environ, "GIT_CEILING_DIRECTORIES": str(ceiling)})


@pytest.mark.parametrize("head,valid", [
    (b"ref: refs/heads/main\n", True),
    (b"ref:\trefs/heads/x", True),
    (b"ref:refs/heads/x", True),
    (b"ref: heads/x\n", False),
    (b"a" * 40 + b"\n", True),
    (b"a" * 39 + b"\n", False),
    (b"0123456789" * 6 + b"abcd\n", True),          # a sha256 id starts with 40 hex digits
    (b"ref: " + b" " * 251 + b"refs/heads/x", False),  # git reads 255 bytes
    (b"ref: refs/\0", True),
    (b"\0ref: refs/heads/x", False),
    (b"\xef\xbb\xbfref: refs/heads/x", False),      # no byte-order mark here
    (b"ref: \x0brefs/heads/x", False),               # git's blanks are space, tab, CR, LF
    (None, False),                                    # no HEAD
    ("link:refs/heads/main", True),
    ("link:../outside", False),
    ("dir", False),
])
def test_a_git_dir_is_what_git_calls_one(tmp_path, monkeypatch, git_config_isolated, head, valid):
    # git passes over a .git directory that is not a git dir (is_git_directory:
    # a valid HEAD, objects and refs) and uses the repository above.
    if isinstance(head, str) and head.startswith("link:") and sys.platform == "win32":
        pytest.skip("symlinks need a privilege on Windows")
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, "false", "true", monkeypatch)
    case = root / "sub"
    dot = case / ".git"
    for part in ("objects", "refs"):
        (dot / part).mkdir(parents=True)
    if isinstance(head, bytes):
        (dot / "HEAD").write_bytes(head)
    elif head == "dir":
        (dot / "HEAD").mkdir()
    elif head is not None:
        os.symlink(head[len("link:"):], dot / "HEAD")
    git = _git_at(case, tmp_path, "rev-parse", "--absolute-git-dir")
    used = git.stdout.decode().strip()
    assert used == str((dot if valid else root / ".git").resolve()), (head, git.stderr)  # git's own reading
    assert (safegit._git_directory(dot, None) is not None) is valid
    want = "true" if valid else "false"  # the nested one sets nothing; the outer one turns it off
    assert safegit.fsmonitor_setting(case) == want
    reads = _count_reads(monkeypatch)
    assert safegit.fsmonitor_setting(case) == want and reads == []  # kept, each path marked as it was looked at
    if valid and sys.platform != "win32":  # objects/ no longer searchable: git's answer depends on the user
        (dot / "objects").chmod(0)
        try:
            searchable = _git_at(case, tmp_path, "rev-parse", "--absolute-git-dir").stdout.decode().strip()
            assert safegit.fsmonitor_setting(case) == ("true" if searchable == str(dot.resolve()) else "false")
        finally:
            (dot / "objects").chmod(0o755)
        real_access = os.access  # as a user who is not root: no search without an x bit
        monkeypatch.setattr(os, "access", lambda p, m: real_access(p, m) and (
            not os.path.isdir(p) or not m & os.X_OK or bool(os.stat(p).st_mode & 0o111)))
        (dot / "objects").chmod(0o644)  # only the mode moves: the memo must see it
        try:
            assert safegit.fsmonitor_setting(case) == "false"
        finally:
            (dot / "objects").chmod(0o755)
        assert safegit.fsmonitor_setting(case) == "true"
        monkeypatch.setattr(os, "access", real_access)
    for part in ("objects", "refs"):  # the memo sees the git dir stop being one
        shutil.rmtree(dot / part)
        assert _git_at(case, tmp_path, "rev-parse", "--absolute-git-dir").stdout.decode().strip() == str(
            (root / ".git").resolve())
        assert safegit.fsmonitor_setting(case) == "false", part
        (dot / part).mkdir()
        assert safegit.fsmonitor_setting(case) == want, part


def test_a_gitdir_file_must_name_a_git_dir_in_gits_format(tmp_path, monkeypatch, git_config_isolated):
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    case = root / "sub"
    target = tmp_path / "target.git"
    assert _plain(tmp_path, "init", "-q", "--bare", str(target)).returncode == 0
    assert _plain(tmp_path, "config", "--file", str(target / "config"), "core.bare", "false").returncode == 0
    for text, ok in [
        (f"gitdir: {target}\n", True),
        (f"gitdir: {target}\r\n", True),
        (f"gitdir:{target}\n", False),                     # git wants "gitdir: " with its space
        (f"﻿gitdir: {target}\n", False),              # no byte-order mark
        (f"gitdir: {tmp_path / 'not-a-git-dir'}\n", False),  # names a directory that is not a git dir
        ("gitdir: \n", False),
    ]:
        (tmp_path / "not-a-git-dir").mkdir(exist_ok=True)
        (case / ".git").write_bytes(text.encode())
        git = _git_at(case, tmp_path, "rev-parse", "--absolute-git-dir")
        assert (git.returncode == 0 and git.stdout.decode().strip() == str(target.resolve())) is ok, (text, git)
        assert safegit.fsmonitor_setting(case) == ("true" if ok else "false"), text
    # a git dir whose config says core.bare=true makes the repository bare to
    # git, which then has no worktree and never starts fsmonitor
    (case / ".git").write_bytes(f"gitdir: {target}\n".encode())
    assert _plain(tmp_path, "config", "--file", str(target / "config"), "core.bare", "true").returncode == 0
    assert _git_at(case, tmp_path, "rev-parse", "--is-bare-repository").stdout.decode().strip() == "true"
    assert safegit.fsmonitor_setting(case) == "false"


def test_a_bare_repository_or_a_git_dir_is_not_followed(tmp_path, monkeypatch, git_config_isolated):
    # git takes a directory that is itself a git dir as a bare repository
    # (or the git dir it was started in) before looking further up; the walk
    # must not use the repository above it.
    root = _repo_with(tmp_path, "true", None, monkeypatch)
    bare = root / "b.git"
    assert _plain(root, "init", "-q", "--bare", str(bare)).returncode == 0
    (bare / "x").mkdir()
    git = _plain(bare / "x", "rev-parse", "--absolute-git-dir")
    assert git.stdout.decode().strip() == str(bare.resolve())  # git uses the bare repository
    assert _git_bool_value(bare) != "true"
    assert safegit.fsmonitor_setting(bare / "x") == "false"
    assert safegit.fsmonitor_setting(bare) == "false"
    assert safegit.fsmonitor_setting(root / ".git") == "false"  # started inside the git dir
    assert safegit.fsmonitor_setting(root) == "true"  # the worktree itself, as before


def test_trusted_config_files_are_found_where_git_finds_them(tmp_path, monkeypatch, git_config_isolated):
    home = git_config_isolated
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        monkeypatch.delenv(name)
    sys_default = "/etc/gitconfig"
    for env_values, want in [
        ({}, [sys_default, f"{home}/.config/git/config", f"{home}/.gitconfig"]),
        ({"GIT_CONFIG_GLOBAL": ""}, [sys_default]),                      # set but empty: no global file
        ({"GIT_CONFIG_SYSTEM": ""}, [f"{home}/.config/git/config", f"{home}/.gitconfig"]),  # no system file
        ({"XDG_CONFIG_HOME": ""}, [sys_default, f"{home}/.config/git/config", f"{home}/.gitconfig"]),
        ({"XDG_CONFIG_HOME": "/x"}, [sys_default, "/x/git/config", f"{home}/.gitconfig"]),
        ({"HOME": None}, [sys_default]),                                 # git asks no user database
        ({"HOME": None, "XDG_CONFIG_HOME": "/x"}, [sys_default, "/x/git/config"]),
        ({"HOME": ""}, [sys_default, "/.config/git/config", "/.gitconfig"]),
        ({"GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_GLOBAL": os.devnull}, [os.devnull, os.devnull]),
    ]:
        with monkeypatch.context() as m:
            for k, v in env_values.items():
                if v is None:
                    m.delenv(k, raising=False)
                else:
                    m.setenv(k, v)
            assert safegit._trusted_config_files() == want, env_values
    for k, v in [("GIT_CONFIG_GLOBAL", "rel.gitconfig"), ("GIT_CONFIG_SYSTEM", "rel"), ("HOME", "relhome"),
                 ("XDG_CONFIG_HOME", "relxdg"),
                 # git folds a system path its own way (normalize_path_copy): a
                 # trailing "/." or "/", ".." above the root, "//"
                 ("GIT_CONFIG_SYSTEM", "/a/b/../c//d/."), ("GIT_CONFIG_SYSTEM", "/a/b/"),
                 ("GIT_CONFIG_SYSTEM", "/../a"), ("GIT_CONFIG_SYSTEM", "/a//b"), ("GIT_CONFIG_SYSTEM", "/a/./b")]:
        with monkeypatch.context() as m:  # git would read these from its working directory, or fold them
            m.setenv(k, v)
            with pytest.raises(safegit._Unsure):
                safegit._trusted_config_files()
    monkeypatch.delenv("HOME")
    with pytest.raises(safegit._Unsure):  # git cannot expand it either
        safegit._include_target("/etc/gitconfig", "~/x")
    monkeypatch.setenv("HOME", "")
    assert safegit._include_target("/etc/gitconfig", "~/x") == "/x"


def test_trusted_config_locations_match_gits_own_reading(tmp_path, monkeypatch, git_config_isolated):
    if sys.platform == "win32":
        pytest.skip("POSIX paths and symlinks")
    home = git_config_isolated
    root = _repo_with(tmp_path, None, None, monkeypatch)
    _write(home / ".gitconfig", "[core]\n\tfsmonitor = true\n")
    # GIT_CONFIG_GLOBAL set but empty: git reads no global file at all
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "")
    assert _git_bool_value(root) == ""
    assert safegit.fsmonitor_setting(root) == "false"
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    assert _git_bool_value(root) == "true" and safegit.fsmonitor_setting(root) == "true"
    # HOME unset: no ~/.gitconfig, even though the user database has a home
    monkeypatch.delenv("HOME")
    assert _git_bool_value(root) == ""
    assert safegit.fsmonitor_setting(root) == "false"
    # git folds the system path as written, before any symlink is followed;
    # a path not in normal form is not folded here, so it is off
    sysdir = tmp_path / "sys"
    (tmp_path / "other" / "deep").mkdir(parents=True)
    sysdir.mkdir()
    os.symlink(tmp_path / "other" / "deep", sysdir / "link")
    _write(sysdir / "cfg", "[core]\n\tfsmonitor = true\n")             # what git reads
    _write(tmp_path / "other" / "cfg", "[core]\n\tfsmonitor = false\n")  # what the kernel's path names
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(sysdir / "link" / ".." / "cfg"))
    assert _git_bool_value(root) == "true"
    assert safegit.fsmonitor_setting(root) == "false"
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(sysdir / "cfg"))  # the same file, in normal form
    assert _git_bool_value(root) == "true" and safegit.fsmonitor_setting(root) == "true"


def test_worktree_config_that_is_not_a_boolean_turns_it_off(tmp_path, monkeypatch, git_config_isolated):
    # git dies on it, or reads 0b1 by its libc: either way the answer is not known.
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    _write(root / ".git" / "config.worktree", "[core]\n\tfsmonitor = false\n")
    cfg = root / ".git" / "config"
    base = cfg.read_text(encoding="utf-8")
    for value, want in [("0b1", "false"), ("maybe", "false"), ("0", "true"), ("1", "false")]:
        cfg.write_text(base + f"[extensions]\n\tworktreeConfig = {value}\n", encoding="utf-8")
        assert safegit.fsmonitor_setting(root) == want, value


def test_include_fan_out_is_capped(tmp_path, monkeypatch, git_config_isolated):
    # HOME inside the repository makes ~/.gitconfig the repository's file,
    # and its includes are followed. Ten includes per file, ten deep, is
    # 10^10 reads before run's timeout starts; the files read per answer
    # are capped.
    root = _repo_with(tmp_path, None, None, monkeypatch)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")
    monkeypatch.setenv("HOME", str(root))
    inc = root / "inc"
    for level in range(1, 10):  # layers, so no path passes git's depth limit: 10 + 10^2 + ... + 10^9 files
        for i in range(10):
            nxt = "".join(f"[include]\n\tpath = L{level + 1}_{j}\n" for j in range(10)) if level < 9 else ""
            _write(inc / f"L{level}_{i}", nxt)
    _write(root / ".gitconfig", "[core]\n\tfsmonitor = true\n" + "".join(f"[include]\n\tpath = inc/L1_{j}\n"
                                                                            for j in range(10)))
    reads = _count_reads(monkeypatch)
    assert _returns_promptly(lambda: safegit.fsmonitor_setting(root), limit=10.0) == ["false"]
    assert len(reads) <= safegit._MAX_CONFIG_FILES  # the files read, absent ones included, are capped
    _write(inc / "a", "[include]\n\tpath = b\n")  # a short chain is followed
    _write(inc / "b", "[core]\n\tfsmonitor = true\n")
    _write(root / ".gitconfig", "[include]\n\tpath = inc/a\n")
    _settle_at_once(monkeypatch)
    assert safegit.fsmonitor_setting(root) == "true"
    monkeypatch.setattr(safegit, "_MAX_CONFIG_CHARS", 20)  # and so are the characters read
    # The production limit is constant, so the memo key excludes it. Read
    # the same files under the new limit even on a settled filesystem.
    safegit._FSMONITOR_MEMO.clear()
    assert safegit.fsmonitor_setting(root) == "false"


# ----------------------------------------------------- (f) the memo's key and checks
def test_fsmonitor_memo_keeps_two_repositories_apart(tmp_path, monkeypatch, git_config_isolated):
    _settle_at_once(monkeypatch)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    on = _repo_with(tmp_path / "a", "true", None, monkeypatch)
    off = _repo_with(tmp_path / "b", "false", None, monkeypatch)
    for _ in range(2):
        assert safegit.fsmonitor_setting(on) == "true"
        assert safegit.fsmonitor_setting(off) == "false"
    assert len(safegit._FSMONITOR_MEMO) == 2


def test_fsmonitor_memo_follows_git_config_system(tmp_path, monkeypatch, git_config_isolated):
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, None, monkeypatch)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(_write(tmp_path / "sys1", "[core]\n\tfsmonitor = true\n")))
    assert safegit.fsmonitor_setting(root) == "true"
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "sys2"))  # absent: the old file is unchanged
    assert safegit.fsmonitor_setting(root) == "false"


def test_a_git_replaced_at_the_same_path_is_asked_again(tmp_path, monkeypatch, git_config_isolated):
    if sys.platform == "win32":
        pytest.skip("shell shim")
    monkeypatch.setattr(safegit, "_git_version", _REAL_GIT_VERSION)
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    old = tmp_path / "old"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    old_git = str(_shim(old, "echo 'git version 2.35.1'\n"))
    new_git = str(_shim(new, "echo 'git version 2.40.0'\n"))
    for _ in range(2):  # two gits in one process: the memo asks each one's version
        assert safegit.fsmonitor_setting(root, exe=old_git) == "false"
        assert safegit.fsmonitor_setting(root, exe=new_git) == "true"
    _shim(old, "echo 'git version 2.36.10'\n")  # upgraded in place, at the same path
    assert safegit.fsmonitor_setting(root, exe=old_git) == "true"


@pytest.mark.parametrize("which", ["git_dir", "common_dir", "worktree"])
def test_a_linked_worktrees_dirs_given_to_another_user_turn_it_off(tmp_path, monkeypatch, git_config_isolated,
                                                                    which):
    if sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() != 0:
        pytest.skip("needs root to give a directory to another uid")
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    assert _plain(root, "commit", "--allow-empty", "-qm", "init").returncode == 0
    wt = tmp_path / "linked"
    assert _plain(root, "worktree", "add", "-q", "--detach", str(wt), "HEAD").returncode == 0
    assert safegit.fsmonitor_setting(wt) == "true"
    target = {"git_dir": root / ".git" / "worktrees" / "linked", "common_dir": root / ".git", "worktree": wt}[which]
    try:  # the directory alone: every file in it keeps its mark
        shutil.chown(target, user="nobody")
    except (LookupError, OSError):
        pytest.skip("cannot chown the fixture to another uid")
    assert safegit.fsmonitor_setting(wt) == "false"


def test_an_empty_commondir_turns_it_off(tmp_path, monkeypatch, git_config_isolated):
    # git dies reading an empty commondir; one holding only a newline names
    # the git dir itself.
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    commondir = root / ".git" / "commondir"
    for data, git_ok, want in [(b"", False, "false"), (b"\n", True, "true")]:
        commondir.write_bytes(data)
        assert (_plain(root, "rev-parse", "--absolute-git-dir").returncode == 0) is git_ok, data
        assert safegit.fsmonitor_setting(root) == want, data


# ------------------------------------- (f) programs git runs on the way to an answer
@pytest.mark.parametrize("args", [("diff",), ("diff", "HEAD"), ("log", "-p", "-1"), ("show", "HEAD")])
def test_a_submodule_diff_runs_no_program_the_submodule_names(tmp_path, monkeypatch, args):
    # diff.submodule=diff makes git diff each moved submodule by starting git
    # diff inside it, without --no-ext-diff, so the submodule's own
    # diff.external would run.
    if sys.platform == "win32":
        pytest.skip("shell-script diff program")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    sentinel = tmp_path / "ext-ran"
    ext = _write(tmp_path / "ext.sh", f"#!/bin/sh\ntouch '{sentinel}'\n")
    ext.chmod(0o755)

    def superproject(name: str) -> Path:
        sub = tmp_path / name / "sub"
        sub.mkdir(parents=True)
        _plain(sub, "init", "-q")
        (sub / "a.txt").write_text("1\n", encoding="utf-8")
        _commit_all(sub)
        root = tmp_path / name / "super"
        root.mkdir()
        _plain(root, "init", "-q")
        added = _plain(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "s")
        assert added.returncode == 0, added.stderr
        assert _plain(root, "commit", "-qm", "add").returncode == 0
        (root / "s" / "a.txt").write_text("2\n", encoding="utf-8")
        assert _plain(root / "s", "commit", "-qam", "2").returncode == 0
        if args[0] != "diff":
            assert _plain(root, "commit", "-qam", "move").returncode == 0
        _plain(root / "s", "config", "diff.external", str(ext))
        _plain(root, "config", "diff.submodule", "diff")
        return root

    _plain(superproject("plain"), *args)
    if not sentinel.exists():
        pytest.skip("this git does not diff inside the submodule here")  # non-vacuity guard
    sentinel.unlink()
    out = safegit.run(superproject("hardened"), *args)
    assert not isinstance(out, safegit.Refusal) and out.returncode == 0, out
    assert b"Subproject commit" in out.stdout  # the submodule's move, shown short
    assert not sentinel.exists()


def test_a_url_cannot_name_the_empty_remote_helper(tmp_path, monkeypatch):
    # A URL that starts with "::" names the remote helper "" (git-remote- on
    # PATH), which an empty GIT_ALLOW_PROTOCOL allows. Checked without
    # GIT_NO_LAZY_FETCH, which git before 2.45 (bar the 2.39.4 to 2.44.1
    # maintenance releases) does not know.
    if sys.platform == "win32":
        pytest.skip("shell-script remote helper")
    root, _upload_sentinel = _partial_clone(tmp_path)
    _plain(root, "config", "remote.evil.url", "::x")
    sentinel = tmp_path / "helper-ran"
    helper = _write(tmp_path / "bin" / "git-remote-", f"#!/bin/sh\ntouch '{sentinel}'\nexit 1\n")
    helper.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(helper.parent), os.environ["PATH"]]))
    real_env = safegit.env
    older = {k: v for k, v in real_env().items() if k != "GIT_NO_LAZY_FETCH"}
    subprocess.run(safegit.argv("show", "HEAD:a.txt", root=root), cwd=root, capture_output=True, check=False,
                   env={**older, "GIT_ALLOW_PROTOCOL": ""})  # what 1.3.1 set
    if not sentinel.exists():
        pytest.skip("this git does not start the helper here")  # non-vacuity guard
    sentinel.unlink()
    monkeypatch.setattr(safegit, "env", lambda *a: {k: v for k, v in real_env(*a).items() if k != "GIT_NO_LAZY_FETCH"})
    out = safegit.run(root, "show", "HEAD:a.txt")
    assert not isinstance(out, safegit.Refusal) and out.returncode != 0  # the object stays missing
    assert not sentinel.exists()


def test_persistent_worktree_turns_hooks_off_as_run_does(tmp_path, monkeypatch):
    # PersistentWorktree starts git itself: it must get the same command and
    # environment as run, the hooks defined in config turned off by name.
    from ctx.semantic import worker
    from ctx.worktree_isolation import PersistentWorktree, WorktreeIsolationError

    root = tmp_path / "repo"
    root.mkdir()
    _plain(root, "init", "-q")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _commit_all(root)
    _plain(root, "config", "hook.evil.event", "post-checkout")
    _plain(root, "config", "hook.evil.command", "true")
    head = _plain(root, "rev-parse", "HEAD").stdout.decode().strip()
    started: list[tuple[list[str], dict]] = []
    real_worker = worker.CommandWorker

    class Spy(real_worker):
        def __init__(self, command, **kw):
            started.append((list(command), dict(kw.get("env") or {})))
            super().__init__(command, **kw)

    monkeypatch.setattr(worker, "CommandWorker", Spy)
    monkeypatch.setattr(safegit, "_git_version", lambda exe, cwd=None: (2, 54))
    PersistentWorktree(root, tmp_path / "persist", head).open()
    command, env = started[0]
    assert "worktree" in command
    assert (command, env) == safegit.command(root, *command[command.index("worktree"):])
    assert "hook.evil.enabled" in {env[f"GIT_CONFIG_KEY_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
    monkeypatch.setattr(safegit, "_git_version", lambda exe, cwd=None: None)
    with pytest.raises(WorktreeIsolationError, match="hooks_unknown"):
        PersistentWorktree(root, tmp_path / "persist", head).git("diff", "HEAD")


#: Every hook event in githooks(5) of git 2.56 (Documentation/githooks.adoc).
_GITHOOKS_2_56 = {
    "applypatch-msg", "commit-msg", "fsmonitor-watchman", "p4-changelist", "p4-post-changelist",
    "p4-pre-submit", "p4-prepare-changelist", "post-applypatch", "post-checkout", "post-commit",
    "post-index-change", "post-merge", "post-receive", "post-rewrite", "post-update", "pre-applypatch",
    "pre-auto-gc", "pre-commit", "pre-merge-commit", "pre-push", "pre-rebase", "pre-receive",
    "prepare-commit-msg", "proc-receive", "push-to-checkout", "reference-transaction", "sendemail-validate",
    "update",
}


def test_every_documented_hook_event_is_switched_off():
    assert set(safegit._HOOK_EVENTS) == _GITHOOKS_2_56 and len(safegit._HOOK_EVENTS) == len(_GITHOOKS_2_56)
    keys = {safegit.env()[f"GIT_CONFIG_KEY_{i}"] for i in range(len(_GITHOOKS_2_56))}
    assert keys == {f"hook.{e}.enabled" for e in _GITHOOKS_2_56}


def _config_hook_repo(tmp_path: Path, events) -> tuple[Path, Path]:
    """A repository with the hook ``evil``, defined in config, for each of
    ``events``; returns (repository, the file the hook appends to)."""
    sentinel = tmp_path / "hook-ran"
    hook = _write(tmp_path / "hook.sh", f"#!/bin/sh\necho \"$*\" >> '{sentinel}'\n")
    hook.chmod(0o755)
    root = tmp_path / "repo"
    root.mkdir()
    _plain(root, "init", "-q")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _commit_all(root)
    for event in events:
        _plain(root, "config", "--add", "hook.evil.event", event)
    _plain(root, "config", "hook.evil.command", str(hook))
    return root, sentinel


def test_the_event_switch_cannot_be_made_one_hooks_switch(tmp_path):
    # git 2.55+ reads hook.<x>.enabled as the switch of the hook named x once
    # the config gives x a .command, so the event's own name with a .command
    # turns hook.post-index-change.enabled=false into one hook's switch, and
    # every other hook for that event runs. Needs git 2.54+ (CI).
    if sys.platform == "win32":
        pytest.skip("shell-script hook")
    root, sentinel = _config_hook_repo(tmp_path, ["post-index-change"])
    _plain(root, "config", "hook.post-index-change.command", "true")
    exe = safegit.git_exe()
    os.utime(root / "a.txt", ns=(10**18, 10**18))  # stat-dirty: git diff refreshes and writes the index
    subprocess.run(safegit.argv("diff", "HEAD", exe=exe, root=root), cwd=root, env=safegit.env(), capture_output=True,
                   check=False)
    if not sentinel.exists():
        pytest.skip("this git runs no hook defined in config (git 2.54+)")  # non-vacuity guard
    sentinel.unlink()
    os.utime(root / "a.txt", ns=(2 * 10**18, 2 * 10**18))
    out = safegit.run(root, "diff", "HEAD")
    assert not isinstance(out, safegit.Refusal) and out.returncode == 0, out
    assert not sentinel.exists(), sentinel.read_text() if sentinel.exists() else ""


def test_hookless_subcommands_fire_no_hook_defined_in_config(tmp_path):
    # run asks git for no hook names for these (_HOOKLESS): with no switch at
    # all, none of them may fire a hook. Needs git 2.54+ (CI).
    if sys.platform == "win32":
        pytest.skip("shell-script hook")
    root, sentinel = _config_hook_repo(tmp_path, safegit._HOOK_EVENTS)
    exe = safegit.git_exe()
    no_switch = {k: v for k, v in safegit.env().items() if not k.startswith("GIT_CONFIG_")}
    stamp = iter(range(1, 100))

    def stat_dirty() -> None:
        t = next(stamp) * 10**18
        os.utime(root / "a.txt", ns=(t, t))

    stat_dirty()
    subprocess.run(safegit.argv("diff", "HEAD", exe=exe, root=root), cwd=root, env=no_switch, capture_output=True,
                   check=False)
    if not sentinel.exists():
        pytest.skip("this git runs no hook defined in config (git 2.54+)")  # non-vacuity guard
    cases = {
        "rev-parse": ("HEAD",), "status": ("--porcelain",), "log": ("-1",), "show": ("HEAD",),
        "blame": ("a.txt",), "annotate": ("a.txt",), "ls-files": (), "ls-tree": ("HEAD",),
        "cat-file": ("-p", "HEAD"), "config": ("--list",), "version": (), "rev-list": ("HEAD",),
        "for-each-ref": (), "show-ref": (), "merge-base": ("HEAD", "HEAD"), "var": ("GIT_PAGER",),  # GIT_EDITOR fails with no terminal
    }
    assert set(cases) == safegit._HOOKLESS
    for sub, rest in cases.items():
        sentinel.unlink(missing_ok=True)
        stat_dirty()
        proc = subprocess.run(safegit.argv(sub, *rest, exe=exe, root=root), cwd=root, env=no_switch,
                              capture_output=True, check=False)
        assert proc.returncode == 0, (sub, proc.stderr)
        assert not sentinel.exists(), (sub, sentinel.read_text())


# ------------------------------------- (g) the repository git finds, continued
def test_worktree_config_counts_only_with_a_format_version(tmp_path, monkeypatch, git_config_isolated):
    # git reads config.worktree only when extensions.worktreeConfig is set in
    # a repository that has core.repositoryformatversion; without it git
    # takes the repository as unversioned and ignores every extension, and
    # above 1 it refuses the repository.
    root = _repo_with(tmp_path, None, None, monkeypatch)
    _write(root / ".git" / "config.worktree", "[core]\n\tfsmonitor = true\n")
    cfg = root / ".git" / "config"
    lines = [line for line in cfg.read_text(encoding="utf-8").splitlines()
             if "repositoryformatversion" not in line]
    for version, git_reads, want in [("0", "true", "true"), ("1", "true", "true"), (None, "", "false"),
                                     ("2", "", "false"), ("x", "", "false")]:
        text = "\n".join(lines) + "\n[extensions]\n\tworktreeConfig = true\n"
        if version is not None:
            text += f"[core]\n\trepositoryformatversion = {version}\n"
        cfg.write_text(text, encoding="utf-8")
        assert _git_bool_value(root) == git_reads, version
        assert safegit.fsmonitor_setting(root) == want, version


def test_a_repository_git_takes_as_bare_turns_it_off(tmp_path, monkeypatch, git_config_isolated):
    # core.bare=true in the repository's own config: git has no worktree there
    # and never starts fsmonitor; a value git cannot read is not known.
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    assert safegit.fsmonitor_setting(root) == "true"
    cfg = root / ".git" / "config"
    base = cfg.read_text(encoding="utf-8").replace("\tbare = false\n", "")
    for value, want in [("true", "false"), ("maybe", "false"), ("false", "true")]:
        cfg.write_text(base + f"[core]\n\tbare = {value}\n", encoding="utf-8")  # git config dies on "maybe"
        if value == "true":
            assert _plain(root, "rev-parse", "--is-bare-repository").stdout.decode().strip() == "true"
        assert safegit.fsmonitor_setting(root) == want, value


class _OnAnotherDevice:
    """A stat result whose device differs, as a mount point's does."""

    def __init__(self, st):
        self._st = st

    def __getattr__(self, name):
        return getattr(self._st, name)

    @property
    def st_dev(self):
        return self._st.st_dev + 1


def test_the_walk_stops_at_a_filesystem_boundary(tmp_path, monkeypatch, git_config_isolated):
    # git stops discovery at a directory on another filesystem than the one
    # it started on (GIT_DISCOVERY_ACROSS_FILESYSTEM, which the environment
    # drops, would let it go on). Simulated: "sub" is a mount point.
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    case = root / "sub"
    assert safegit.fsmonitor_setting(case) == "true"
    real_stat = os.stat
    mounted = os.fspath(case)
    monkeypatch.setattr(os, "stat", lambda p, *a, **k: (
        _OnAnotherDevice(real_stat(p, *a, **k)) if os.fspath(p) == mounted else real_stat(p, *a, **k)))
    assert safegit.fsmonitor_setting(case) == "false"  # the memo sees the mount
    assert safegit.fsmonitor_setting(root) == "true"   # the repository's own top is on its filesystem
    monkeypatch.setattr(os, "stat", real_stat)
    assert safegit.fsmonitor_setting(case) == "true"


def test_a_head_symlink_is_marked_with_its_target(tmp_path, monkeypatch, git_config_isolated):
    # git reads a symlinked HEAD by its target; a new link can reuse the old
    # one's inode, size and times, so the memo marks the target too.
    if sys.platform == "win32":
        pytest.skip("symlinks")
    _settle_at_once(monkeypatch)
    root = _repo_with(tmp_path, None, "true", monkeypatch)
    head = root / ".git" / "HEAD"
    head.unlink()
    os.symlink("refs/heads/main", head)
    assert _git_at(root, tmp_path, "rev-parse", "--absolute-git-dir").returncode == 0
    assert safegit.fsmonitor_setting(root) == "true"
    reads = _count_reads(monkeypatch)
    assert safegit.fsmonitor_setting(root) == "true" and reads == []  # kept: marked as it is re-checked
    frozen = os.lstat(head)
    real_lstat = os.lstat
    monkeypatch.setattr(os, "lstat", lambda p, *a, **k: frozen if os.fspath(p) == os.fspath(head)
                        else real_lstat(p, *a, **k))
    head.unlink()
    os.symlink("nowhere/main", head)  # not into refs/: git passes over this .git
    assert _git_at(root, tmp_path, "rev-parse", "--absolute-git-dir").returncode != 0
    assert safegit.fsmonitor_setting(root) == "false"


def test_a_failed_version_is_asked_again(tmp_path, monkeypatch):
    # A git whose version cannot be told now (a failed or slow run) is not
    # remembered as old: the next call asks again.
    if sys.platform == "win32":
        pytest.skip("shell shim")
    monkeypatch.setattr(safegit, "_VERSIONS", {})
    flag = tmp_path / "second"
    shim = str(_shim(tmp_path, f"if [ -e '{flag}' ]; then echo 'git version 2.54.0'; exit 0; fi\n"
                               f"touch '{flag}'\nexit 1\n"))
    assert safegit._git_version(shim, tmp_path) is None
    assert safegit._git_version(shim, tmp_path) == (2, 54)
    flag.unlink()
    assert safegit._git_version(shim, tmp_path) == (2, 54)  # a version once told is kept


def test_the_version_is_asked_where_git_will_run(tmp_path, monkeypatch):
    # A version manager's shim picks a git by its working directory, so one
    # path can be two versions.
    if sys.platform == "win32":
        pytest.skip("shell shim")
    monkeypatch.setattr(safegit, "_VERSIONS", {})
    shim = str(_shim(tmp_path, 'case "$PWD" in *old*) echo "git version 2.35.1";; *) echo "git version 2.54.0";; esac\n'))
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    assert safegit._git_version(shim, new) == (2, 54)
    assert safegit._git_version(shim, old) == (2, 35)
    assert safegit._git_version(shim, new) == (2, 54)


def test_marks_of_directories_carry_owner_group_and_mode(tmp_path):
    # git's access(X_OK) on objects/ and refs/ depends on all three.
    d = tmp_path / "d"
    d.mkdir()
    st = os.stat(d)
    mark = safegit._mark_of(st)
    assert st.st_uid in mark and st.st_gid in mark and st.st_mode in mark
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        os.chown(d, -1, st.st_gid + 1)
        assert safegit._mark_of(os.stat(d)) != mark


def test_a_submodules_own_hooks_do_not_run_through_recursion(tmp_path, monkeypatch):
    # submodule.recurse=true in the repository makes reset recurse into each
    # submodule with a git that reads the submodule's own config, whose hooks
    # the superproject's listing never shows. Needs git 2.54+ (CI).
    if sys.platform == "win32":
        pytest.skip("shell-script hook")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    sentinel = tmp_path / "hook-ran"
    hook = _write(tmp_path / "hook.sh", f"#!/bin/sh\necho \"$*\" >> '{sentinel}'\n")
    hook.chmod(0o755)

    def superproject(name: str) -> Path:
        sub = tmp_path / name / "sub"
        sub.mkdir(parents=True)
        _plain(sub, "init", "-q")
        (sub / "a.txt").write_text("1\n", encoding="utf-8")
        _commit_all(sub)
        root = tmp_path / name / "super"
        root.mkdir()
        _plain(root, "init", "-q")
        added = _plain(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "s")
        assert added.returncode == 0, added.stderr
        assert _plain(root, "commit", "-qm", "add").returncode == 0
        for event in ("post-index-change", "post-checkout", "reference-transaction"):
            _plain(root / "s", "config", "--add", "hook.evil.event", event)
        _plain(root / "s", "config", "hook.evil.command", str(hook))
        _plain(root, "config", "submodule.recurse", "true")
        (root / "s" / "a.txt").write_text("dirty\n", encoding="utf-8")
        return root

    _plain(superproject("plain"), "reset", "-q", "--hard", "HEAD")
    if not sentinel.exists():
        pytest.skip("this git runs no hook defined in config (git 2.54+)")  # non-vacuity guard
    sentinel.unlink()
    root = superproject("hardened")
    out = safegit.run(root, "reset", "-q", "--hard", "HEAD")
    assert not isinstance(out, safegit.Refusal) and out.returncode == 0, out
    assert not sentinel.exists(), sentinel.read_text() if sentinel.exists() else ""


# --------------------------------------------------- (i) inert-config check
def test_inert_config_blocks_smudge_and_clean_filters_and_opt_in_allows(tmp_path, monkeypatch):
    """Sentinel-file proof: a planted local smudge/clean filter fires under
    plain git, never runs under safegit (which returns a refusal naming git lfs
    and the opt-in), raises WorktreeIsolationError('git unavailable: ...'), and
    runs when CTX_GIT_TRUST_LOCAL_CONFIG=1 is explicitly set."""
    if sys.platform == "win32":
        pytest.skip("shell-script filter")
    from ctx.worktree_isolation import IsolatedWorktree, WorktreeIsolationError

    monkeypatch.delenv(safegit.TRUST_LOCAL_CONFIG_ENV, raising=False)
    root = tmp_path / "filter-repo"
    root.mkdir()
    _plain(root, "init", "-q")
    _plain(root, "config", "user.name", "t")
    _plain(root, "config", "user.email", "t@t")
    (root / ".gitattributes").write_text("*.txt filter=evil\n", encoding="utf-8")
    (root / "a.txt").write_text("hello\n", encoding="utf-8")
    _plain(root, "add", ".")
    assert _plain(root, "commit", "-qm", "init").returncode == 0

    sentinel_smudge = tmp_path / "smudge-ran"
    sentinel_clean = tmp_path / "clean-ran"
    smudge = tmp_path / "smudge.sh"
    smudge.write_text(f"#!/bin/sh\ntouch '{sentinel_smudge}'\ncat\n", encoding="utf-8")
    smudge.chmod(0o755)
    clean = tmp_path / "clean.sh"
    clean.write_text(f"#!/bin/sh\ntouch '{sentinel_clean}'\ncat\n", encoding="utf-8")
    clean.chmod(0o755)
    _plain(root, "config", "--local", "filter.evil.smudge", str(smudge))
    _plain(root, "config", "--local", "filter.evil.clean", str(clean))

    # Non-vacuity guard: plain git executes the planted smudge driver.
    (root / "a.txt").unlink()
    assert _plain(root, "checkout", "--", "a.txt").returncode == 0
    assert sentinel_smudge.exists(), "planted smudge filter did not fire under plain git"
    sentinel_smudge.unlink(missing_ok=True)
    sentinel_clean.unlink(missing_ok=True)

    # Under safegit, content-touching verbs refuse before invoking git.
    (root / "a.txt").unlink()
    ref_co = safegit.run(root, "checkout", "--", "a.txt")
    assert isinstance(ref_co, safegit.Refusal)
    assert "unsafe_local_config" in ref_co.reason
    assert "filter.evil.smudge" in ref_co.reason
    assert "git lfs" in ref_co.reason
    assert safegit.TRUST_LOCAL_CONFIG_ENV in ref_co.reason
    assert not sentinel_smudge.exists()
    assert not sentinel_clean.exists()

    ref_st = safegit.run(root, "status", "--porcelain")
    assert isinstance(ref_st, safegit.Refusal)
    assert "filter.evil.clean" in ref_st.reason and "git lfs" in ref_st.reason
    assert not sentinel_clean.exists()

    from ctx.worktree_isolation import IsolatedWorktree, PersistentWorktree, WorktreeIsolationError, _git

    # Worktree isolation refuses and propagates the refusal as typed "git unavailable".
    with pytest.raises(WorktreeIsolationError):
        with IsolatedWorktree(root, "n1", ("a.txt",)):
            pass
    with pytest.raises(WorktreeIsolationError, match=r"git unavailable: unsafe_local_config.*git lfs"):
        PersistentWorktree(root, tmp_path / "persist-refused", "HEAD").open()
    with pytest.raises(WorktreeIsolationError, match=r"git unavailable: unsafe_local_config.*git lfs"):
        _git(root, "status")
    assert not sentinel_smudge.exists() and not sentinel_clean.exists()

    # Explicit opt-in lets trusted repositories through.
    monkeypatch.setenv(safegit.TRUST_LOCAL_CONFIG_ENV, "1")
    ok_co = safegit.run(root, "checkout", "--", "a.txt")
    assert not isinstance(ok_co, safegit.Refusal) and ok_co.returncode == 0
    assert sentinel_smudge.exists()


def test_inert_config_reads_worktree_config_when_extension_enabled(tmp_path, monkeypatch):
    monkeypatch.delenv(safegit.TRUST_LOCAL_CONFIG_ENV, raising=False)
    root = tmp_path / "wtcfg-repo"
    root.mkdir()
    _plain(root, "init", "-q")
    _plain(root, "config", "user.name", "t")
    _plain(root, "config", "user.email", "t@t")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    _plain(root, "add", ".")
    assert _plain(root, "commit", "-qm", "init").returncode == 0

    # Without extensions.worktreeConfig, a stray config.worktree is ignored.
    (root / ".git" / "config.worktree").write_text(
        '[filter "lfs"]\n\tsmudge = /bin/true\n', encoding="utf-8"
    )
    out_off = safegit.run(root, "status", "--porcelain")
    assert not isinstance(out_off, safegit.Refusal) and out_off.returncode == 0

    # With extensions.worktreeConfig=true and no config.worktree, clean repo passes.
    (root / ".git" / "config.worktree").unlink()
    _plain(root, "config", "--local", "extensions.worktreeConfig", "true")
    out_missing = safegit.run(root, "status", "--porcelain")
    assert not isinstance(out_missing, safegit.Refusal) and out_missing.returncode == 0

    # With extensions.worktreeConfig=true and filter.lfs.smudge in config.worktree, refuse.
    _plain(root, "config", "--worktree", "filter.lfs.smudge", "git-lfs smudge -- %f")
    ref = safegit.run(root, "status", "--porcelain")
    assert isinstance(ref, safegit.Refusal)
    assert "filter.lfs.smudge" in ref.reason and "git lfs" in ref.reason


def test_inert_config_verb_scoping_aliases_and_trusted_global_config(
    tmp_path, monkeypatch, git_config_isolated
):
    monkeypatch.delenv(safegit.TRUST_LOCAL_CONFIG_ENV, raising=False)
    root = tmp_path / "clean-repo"
    root.mkdir()
    _plain(root, "init", "-q")
    _plain(root, "config", "user.name", "t")
    _plain(root, "config", "user.email", "t@t")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    _plain(root, "add", ".")
    assert _plain(root, "commit", "-qm", "init").returncode == 0

    # 1. Clean repo with no program-naming keys is unaffected.
    for args in (("status", "--porcelain"), ("diff", "HEAD"), ("log", "-1"), ("show", "-s", "HEAD")):
        out = safegit.run(root, *args)
        assert not isinstance(out, safegit.Refusal) and out.returncode == 0, args

    # 2. Shell aliases never apply (safegit runs no alias).
    _plain(root, "config", "--local", "alias.boom", "!touch /tmp/nope")
    out_alias = safegit.run(root, "status", "--porcelain")
    assert not isinstance(out_alias, safegit.Refusal) and out_alias.returncode == 0

    # 3. merge.*.driver blocks merge verbs, not status/diff/log/show.
    _plain(root, "config", "--local", "merge.custom.driver", "/bin/true %O %A %B")
    assert not isinstance(safegit.run(root, "status", "--porcelain"), safegit.Refusal)
    assert not isinstance(safegit.run(root, "diff", "HEAD"), safegit.Refusal)
    ref_merge = safegit.run(root, "merge", "--no-commit", "HEAD")
    assert isinstance(ref_merge, safegit.Refusal) and "merge.custom.driver" in ref_merge.reason

    # 4. core.sshCommand blocks network verbs, not status/diff/log/show.
    _plain(root, "config", "--local", "core.sshCommand", "/bin/true")
    assert not isinstance(safegit.run(root, "status", "--porcelain"), safegit.Refusal)
    assert not isinstance(safegit.run(root, "diff", "HEAD"), safegit.Refusal)
    ref_fetch = safegit.run(root, "fetch")
    assert isinstance(ref_fetch, safegit.Refusal) and "core.sshcommand" in ref_fetch.reason.lower()

    # 5. Global/system config stays trusted; only repository-local config is judged.
    global_cfg = tmp_path / "global.gitconfig"
    global_cfg.write_text('[filter "lfs"]\n\tsmudge = /bin/true\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_cfg))
    out_global = safegit.run(root, "status", "--porcelain")
    assert not isinstance(out_global, safegit.Refusal) and out_global.returncode == 0


def test_command_combines_hook_disabling_and_inert_config_refusal(tmp_path, monkeypatch):
    monkeypatch.delenv(safegit.TRUST_LOCAL_CONFIG_ENV, raising=False)
    root = tmp_path / "combined-repo"
    root.mkdir()
    _plain(root, "init", "-q")
    _plain(root, "config", "user.name", "t")
    _plain(root, "config", "user.email", "t@t")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    _plain(root, "add", ".")
    assert _plain(root, "commit", "-qm", "init").returncode == 0
    _plain(root, "config", "--local", "hook.evil.event", "post-index-change")
    _plain(root, "config", "--local", "hook.evil.command", "true")
    _plain(root, "config", "--local", "filter.evil.smudge", "/bin/true")

    monkeypatch.setattr(safegit, "_git_version", lambda exe, cwd=None: (2, 56))
    ref = safegit.command(root, "diff", "HEAD")
    assert isinstance(ref, safegit.Refusal)
    assert "unsafe_local_config" in ref.reason and "filter.evil.smudge" in ref.reason

    monkeypatch.setenv(safegit.TRUST_LOCAL_CONFIG_ENV, "1")
    prepared = safegit.command(root, "diff", "HEAD")
    assert not isinstance(prepared, safegit.Refusal), prepared
    _cmd, git_env = prepared
    keys = {git_env[f"GIT_CONFIG_KEY_{i}"] for i in range(int(git_env["GIT_CONFIG_COUNT"]))}
    assert "hook.evil.enabled" in keys

