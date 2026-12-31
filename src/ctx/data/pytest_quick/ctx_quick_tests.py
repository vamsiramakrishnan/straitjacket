"""pytest plugin behind ``[tests] quick`` (ctx.quicktests). It runs in the
project's own interpreter, so it imports nothing from ctx.

pytest-testmon knows which tests reach the code that changed. Those run first.
If one fails, the run stops there and says so; if they all pass, the rest of
the suite follows in the same run. So a green result is always the whole
suite's, and testmon missing a test costs time, never a failure.
"""
import copy
import hashlib
import json
import os
import shlex
import sys
import time

import pytest

HOME = os.environ.pop("CTX_QUICK_TESTS", "")
MIN_SECONDS = float(os.environ.pop("CTX_QUICK_TESTS_MIN_SECONDS", "30") or 30)
#: A suite left alone (too fast, or testmon failed) is looked at again after a week, and a recording is renewed.
WEEK = 7 * 86400
#: Asked for by hand: the reader wants exactly those tests, or another mode.
NARROW = ("-k", "-m", "--deselect", "--lf", "--last-failed", "--ff", "--failed-first", "--sw", "--stepwise", "--ignore",
          "--co", "--collect-only", "--testmon", "--no-testmon", "-n", "--numprocesses", "--fixtures", "--markers", "--cov")
#: A project's own configuration may say this and still mean its whole suite.
SUITE = ("-m", "--ignore")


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


def narrowed(args, allow=()):
    return any("::" in a or any(a == n or a.startswith(n + "=") or (len(n) == 2 and a.startswith(n) and a[1] != "-")
                                for n in NARROW if n not in allow) or a.startswith("--cov") for a in map(str, args))


def alive(pid):
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError, TypeError):
        return False
    return True


class Quick:
    def __init__(self, config):
        self.config, self.start, self.crashed, self.said = config, time.time(), False, ""
        key = hashlib.sha256(json.dumps([str(config.rootpath), sys.version]).encode()).hexdigest()[:16]
        self.path, self.db = os.path.join(HOME, key + ".json"), os.path.join(HOME, key + ".testmon")
        try:
            with open(self.path, encoding="utf-8") as h:
                self.state = json.load(h)
        except (OSError, ValueError):
            self.state = {}
        s = self.state
        recent = time.time() - s.get("at", 0) < WEEK
        self.first, self.done, self.total, self.failing = 0, 0, 0, set()
        if s.get("off") and recent:
            self.mode = "plain"
        elif s.get("recording"):
            # Another run is recording now, or one was killed (a tool's time limit): never try that again and again.
            self.mode = "plain"
            if not alive(s["recording"]):
                self.save(off="the recording run was cut short")
                self.said = "off for a week: the slower recording run did not finish. This was a normal run."
        elif s.get("total") and time.time() - s.get("recorded", 0) < WEEK and os.path.exists(self.db):
            self.mode = "first"
        elif top_level(config):
            self.mode = "record"
        else:
            self.mode = "plain"
        if self.mode in ("first", "record"):
            if self.mode == "record":
                self.save(recording=os.getpid())
                for end in ("", "-shm", "-wal"):
                    try:
                        os.unlink(self.db + end)
                    except OSError:
                        pass
            os.environ["TESTMON_DATAFILE"] = self.db
            config.option.testmon = config.option.testmon_forceselect = True
            config.option.testmon_nocollect = self.mode == "first"

    def save(self, **state):
        self.state = dict(state, at=time.time())
        try:
            tmp = f"{self.path}.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as h:
                json.dump(self.state, h)
            os.replace(tmp, self.path)
        except OSError:
            pass

    @pytest.hookimpl(trylast=True)
    def pytest_sessionstart(self, session):  # testmon has opened its data by now
        self.session = session
        os.environ.pop("TESTMON_DATAFILE", None)
        if self.mode == "first":  # it may choose, but not leave anything out
            asked = self.config.testmon_config = copy.copy(self.config.testmon_config)
            object.__setattr__(asked, "select", False)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_collection_modifyitems(self, items):
        before = list(items)
        yield
        self.total, self.ids = len(items), {item.nodeid for item in items}
        if self.mode != "first":
            return
        rest = getattr(self.config.pluginmanager.get_plugin("TestmonSelect"), "_deselected", 0)
        cut = len(items) - rest
        rank = {id(item): n >= cut for n, item in enumerate(items)}
        # testmon sorts by duration; the project's own order is kept within each part.
        order = [item for item in before if id(item) in rank]
        if 0 < cut < len(items) and len(order) == len(items):
            items[:] = sorted(order, key=lambda item: rank[id(item)])
            self.first = cut

    def pytest_runtest_logreport(self, report):
        if report.failed:
            self.failing.add(report.nodeid)

    @pytest.hookimpl(trylast=True)
    def pytest_runtest_logfinish(self):
        self.done += 1
        # A test that already failed in the last whole run must not keep the others from running.
        if self.done == self.first and self.failing - set(self.state.get("failing", ())) and not self.stopped():
            self.session.shouldfail = "the tests this change can reach"
            self.said = (f"{len(self.failing):,} of the {self.first:,} tests this change can reach failed, so the other "
                         f"{self.total - self.first:,} were not run. They follow by themselves once these pass.")

    def pytest_internalerror(self):
        self.crashed = True

    def stopped(self):
        return bool(self.session.shouldstop or self.session.shouldfail)

    @pytest.hookimpl(trylast=True)
    def pytest_unconfigure(self):
        whole = hasattr(self, "session") and not self.crashed and not self.stopped() and self.done == self.total > 0
        if self.crashed and self.mode != "plain":
            self.save(off="testmon failed")
            self.said = "off for a week: testmon failed. Run the command again for a normal run."
        elif self.mode == "record":
            seconds = time.time() - self.start
            if not whole:  # stopped early (-x) or by hand: record another time
                self.save()
            elif seconds < MIN_SECONDS:
                self.save(off=f"the whole suite takes {seconds:.0f} s")
            else:
                self.save(total=self.total, failing=sorted(self.failing), recorded=time.time())
                self.said = "this run recorded which code each test reaches, which made it slower. The next ones are not."
        elif self.mode == "first" and whole:
            # A run of one folder says nothing about the tests outside it that were failing before.
            outside = set(self.state.get("failing", ())) - self.ids
            self.save(total=self.total, failing=sorted(self.failing | outside), recorded=self.state.get("recorded"))
            if self.first:
                self.said = f"all {self.total:,} tests ran, the {self.first:,} this change can reach first."
        if self.said:
            print(f"ctx quick tests: {self.said}", flush=True)


def top_level(config):
    """Started for the whole project or a folder right under it: worth recording."""
    root = os.path.realpath(str(config.rootpath))
    paths = [os.path.realpath(os.path.join(str(config.invocation_params.dir), str(a))) for a in config.args]
    return all(os.path.isdir(p) and (p == root or os.path.dirname(p) == root) for p in paths)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    if (not HOME or hasattr(config, "workerinput") or narrowed([*config.invocation_params.args, *ENV_ARGS])
            or narrowed(config.getini("addopts"), allow=SUITE)
            or any(os.path.isfile(os.path.join(str(config.invocation_params.dir), str(a))) for a in config.args)):
        return
    if not hasattr(config.option, "testmon"):
        config.add_cleanup(lambda: print("ctx quick tests: off, pytest-testmon is not installed in this Python.", flush=True))
        return
    try:
        os.makedirs(HOME, exist_ok=True)
        if not os.access(HOME, os.W_OK):  # a sandbox: testmon could not open its record
            return
        config.pluginmanager.register(Quick(config), "ctx-quick-tests-run")
    except OSError:
        pass
