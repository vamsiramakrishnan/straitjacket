"""pytest plugin behind ``[tests] quick`` (ctx.quicktests). It runs in the
project's own interpreter, so it imports nothing from ctx.

After an edit, pytest-testmon runs only the tests that reach the edited code.
That can miss failures (a cached object, a child process, a data file), so it
never has the last word: once a quick pass is green and nothing has changed
since, the same command runs the full suite. Every quick pass says so in the
last line it prints.
"""
import hashlib
import json
import os
import re
import shlex
import stat
import sys
import time

import pytest

HOME = os.environ.pop("CTX_QUICK_TESTS", "")
MIN_SECONDS = float(os.environ.pop("CTX_QUICK_TESTS_MIN_SECONDS", "30") or 30)
#: A command left alone (too fast, or testmon failed) is looked at again after a week.
OFF_SECONDS = 7 * 86400
#: Written by tools, never read by a test as data. Any other folder counts, hidden or not.
SKIP_DIRS = {"__pycache__", "node_modules", ".git", ".hg", ".svn", ".pytest_cache",
             ".hypothesis", ".mypy_cache", ".ruff_cache", ".tox", ".nox", ".idea", ".vscode"}
SKIP_DIRS.add(os.environ.pop("CTX_QUICK_TESTS_SKIP", ""))  # ctx's own notes, which change with every command
#: Asked for by hand: the reader wants exactly those tests, or another mode.
NARROW = ("-k", "-m", "--deselect", "--lf", "--last-failed", "--ff", "--failed-first", "--sw", "--stepwise", "--ignore",
          "--co", "--collect-only", "--testmon", "--no-testmon", "-n", "--numprocesses", "--fixtures", "--markers", "--cov")
#: A project's own configuration may say this and still mean its whole suite.
SUITE = ("-m", "--ignore")
#: Options that change what is printed or when to stop, not which tests there are.
DISPLAY = re.compile(r"-[qvsxl]+$|-r.+|--(tb|maxfail|durations|durations-min|color|capture|show-capture|verbosity|basetemp)=.*"
                     r"|--(quiet|verbose|exitfirst|showlocals|no-header|no-summary|full-trace)$")
DISPLAY_VALUE = {"-r", "--tb", "--maxfail", "--durations", "--durations-min", "--color", "--capture", "--show-capture",
                 "--verbosity", "--basetemp"}


def _undo_environment():
    """A pytest that a test starts must not inherit this plugin."""
    here = os.path.dirname(os.path.abspath(__file__))
    for name, sep, ours in (("PYTHONPATH", os.pathsep, here), ("PYTEST_ADDOPTS", " ", "-pctx_quick_tests")):
        left = [p for p in os.environ.get(name, "").split(sep) if p != ours]
        if any(left):
            os.environ[name] = sep.join(left)
        else:
            os.environ.pop(name, None)


_undo_environment()
ENV_ARGS = shlex.split(os.environ.get("PYTEST_ADDOPTS", ""))


def suite_options(args):
    """The options that can change which tests there are, or their results: each set keeps its own record."""
    out, skip = [], False
    for a in map(str, args):
        if skip:
            skip = False
        elif a in DISPLAY_VALUE:
            skip = True
        elif not DISPLAY.match(a):
            out.append(a)
    return out


def fingerprint(root):
    """(every file by path, size and time, the Python files by content). What is behind a linked folder is not seen."""
    h, code = hashlib.sha256(), hashlib.sha256()
    for top, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS
                         and not os.path.exists(os.path.join(top, d, "pyvenv.cfg")))
        for f in sorted(files):
            if f.startswith((".coverage", ".DS_Store")) or f.endswith(".pyc"):
                continue
            try:
                s = os.stat(os.path.join(top, f))
                name = os.path.join(top, f).encode("utf-8", "surrogateescape")
                if f.endswith(".py") and stat.S_ISREG(s.st_mode):
                    with open(name, "rb") as p:
                        code.update(name + b"\0" + hashlib.sha256(p.read()).digest())
            except OSError:
                continue
            h.update(name + f"\0{s.st_size}\0{s.st_mtime_ns}\n".encode())
    return h.hexdigest(), code.hexdigest()


def narrowed(args, allow=()):
    return any("::" in a or any(a == n or a.startswith(n + "=") or (len(n) == 2 and a.startswith(n) and a[1] != "-")
                                for n in NARROW if n not in allow) or a.startswith("--cov") for a in map(str, args))


class Quick:
    def __init__(self, config):
        self.config, self.start, self.crashed = config, time.time(), False
        root = str(config.rootpath)
        key = hashlib.sha256(json.dumps([root, sys.version, list(map(str, config.args)), suite_options(
            [*config.getini("addopts"), *ENV_ARGS, *config.invocation_params.args])]).encode()).hexdigest()[:16]
        self.root, self.path, self.db = root, os.path.join(HOME, key + ".json"), os.path.join(HOME, key + ".testmon")
        try:
            with open(self.path, encoding="utf-8") as h:
                self.state = json.load(h)
        except (OSError, ValueError):
            self.state = {}
        s = self.state
        self.before, code = fingerprint(root)
        if s.get("off") and time.time() - s.get("at", 0) < OFF_SECONDS:
            self.mode = "plain"
        elif not (s.get("total") and os.path.exists(self.db)):
            self.mode = "learn"
        # Only a change to Python code earns another quick run: testmon follows nothing else. So a
        # data file, or a log written on every run, never stands between a green one and the whole suite.
        elif s.get("green") == "quick" and s.get("code") == code:
            self.mode = "full"
        else:
            self.mode = "quick"
        if self.mode in ("learn", "quick"):
            if self.mode == "learn":
                for end in ("", "-shm", "-wal"):
                    try:
                        os.unlink(self.db + end)
                    except OSError:
                        pass
            os.environ["TESTMON_DATAFILE"] = self.db
            config.option.testmon = config.option.testmon_forceselect = True

    @pytest.hookimpl(trylast=True)
    def pytest_sessionstart(self):  # testmon has opened its data by now
        os.environ.pop("TESTMON_DATAFILE", None)

    def pytest_internalerror(self):
        self.crashed = True

    @pytest.hookimpl(trylast=True)
    def pytest_unconfigure(self, config):
        if self.mode == "plain":
            return
        stats = getattr(config.pluginmanager.get_plugin("terminalreporter"), "stats", {})
        n = {k: len(stats.get(k, ())) for k in ("passed", "failed", "error", "skipped", "xfailed", "xpassed")}
        ran, bad, s = sum(n.values()), n["failed"] + n["error"], self.state
        failing = sorted({r.nodeid for k in ("failed", "error") for r in stats.get(k, ()) if hasattr(r, "nodeid")})
        status = getattr(self, "status", 1)
        whole = not self.crashed and status in (0, 1, 5)
        say, (after, code) = "", fingerprint(self.root)
        # A file changed while the suite ran: it passed, but not as the files are now.
        passed = "full" if whole and not bad and status == 0 and self.before == after else ""
        if self.crashed and self.mode != "full":
            s = {"off": "testmon failed"}
            say = "off for this command: testmon failed. Run it again for a normal full run."
        elif self.mode == "learn" and whole and ran:
            seconds = time.time() - self.start
            # Stopped early (-x): not every test is known yet, so learn again.
            s = {"total": 0 if self.stopped() else ran, "green": passed, "failing": failing}
            if seconds < MIN_SECONDS and not self.stopped():
                s = {"off": f"the whole suite takes {seconds:.0f} s"}
        elif self.mode == "full":
            s["green"], s["failing"] = passed, failing
            whole_pass = whole and not bad and status == 0
            say = f"full run, {ran:,} tests. " + ("Everything passed." if whole_pass else "This is the complete result.")
        elif self.mode == "quick":
            was_full = s.get("green") == "full" and s.get("tree") == self.before == after
            # A test that already failed in the last whole run must not keep the next one away.
            green = whole and (status in (0, 5) or bool(failing) and set(failing) <= set(s.get("failing", ())))
            # Never "full": a change this cannot see (behind a link, outside the project) must
            # not cancel the whole run that the next repeat brings.
            s["green"] = "quick" if green else ""
            say = f"ran {ran:,} of about {s['total']:,} tests, those the change can reach: {n['passed']:,} passed, {bad:,} failed" + \
                (f", {n['skipped']:,} skipped. " if n["skipped"] else ". ")
            say += ("Not a full run. No change seen since the full suite passed; run the same command again for every test." if was_full and green else
                    "Not a full run: run the same command again and it runs every test." if green else
                    "Not a full run: once this is green, run the same command again and it runs every test.")
        s["tree"], s["code"], s["at"] = after, code, time.time()
        try:
            tmp = f"{self.path}.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as h:
                json.dump(s, h)
            os.replace(tmp, self.path)
        except OSError:
            pass
        if say:
            print(f"ctx quick tests: {say}", flush=True)

    def stopped(self):
        return bool(getattr(self, "session", None) and (self.session.shouldstop or self.session.shouldfail))

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        self.session, self.status = session, int(exitstatus)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    if (not HOME or hasattr(config, "workerinput") or narrowed([*config.invocation_params.args, *ENV_ARGS])
            or narrowed(config.getini("addopts"), allow=SUITE)):
        return
    if not hasattr(config.option, "testmon"):
        config.add_cleanup(lambda: print("ctx quick tests: off, pytest-testmon is not installed in this Python.", flush=True))
        return
    try:
        os.makedirs(HOME, exist_ok=True)
        config.pluginmanager.register(Quick(config), "ctx-quick-tests-run")
    except OSError:
        pass
