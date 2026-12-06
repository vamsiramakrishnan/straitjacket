#!/usr/bin/env python3
"""Release-delta eval: digest quality (deterministic). Did the digest change, and did the
traceback ranking fix bloat digests?

What it measures, per tree (BASE and HEAD), through each tree's REAL code:
  1. Needles: a port of HEAD's tests/test_digest_needles.py. A needle line (quiet: a bare
     token; signal: an `ERROR:` line; trace: a 6-line Python traceback ending in
     `ValueError: needle-<seed>`) is planted at the head / middle / tail of a filler stream
     of 2x / 10x / 100x the hook cap (27 cells) and sent through the real PostToolUse path,
     ctx.hook.main_post_tool_use("claude-code"), in-process. The test's assertions become
     recorded booleans, the stored stream is read back with ctx.retrieval, and the decisive
     line of every cell (quiet/signal: the needle; trace: the exception line) is classified
     shown (verbatim `L<n>: text`), addressed (inside an `omitted stdout:La-Lb` span with the
     exact `ctx get run:<id>#stdout --lines a:b` handle) or lost.
  2. Corpus: 38 realistic outputs (1 MB raw) replayed through (a) the real `ctx run -- argv`
     CLI (ctx.cli.main) and (b) the real PostToolUse hook; digest bytes, bytes//4 token
     estimates and tiktoken tokens (when installed) per input and per family, every digest
     compared between the arms with the run id masked. BASE is run a second time as a noise
     floor (skip with --no-noise-floor).
The corpus is built at run time into <out-dir>/digest_quality/corpus.json from: the HEAD
tree's own evals/coverage_corpus.py (live cargo test, pip list, ps aux, find, plus its replay
fixtures), real pytest runs (traceback depths 3..400, 8/40/150 failing tests, chained,
RecursionError, --tb variants, a passing control), live python crash scripts, synthetic
service logs, a jest and a java trace, and three stress logs. It is shared by both arms, so
the arms read byte-identical inputs. `ctx run` replays each input via a patched spawn
inside the arm's own process (ctx.execution.capture_process), so no stub is put on PATH.

How to run (from the repo root; the two release tags become sibling worktrees):
  git fetch --tags origin
  git worktree add ../sj-v1.2.2 v1.2.2
  git worktree add ../sj-v1.3.0 v1.3.0
  python evals/release_delta/digest_quality.py \
      --base-src ../sj-v1.2.2/src --head-src ../sj-v1.3.0/src --out-dir <dir>
Launch it with a Python 3.11+ that has ctx's dependencies installed (and pytest, plus tiktoken
for the token rows): the arms and the corpus build reuse sys.executable. It is Linux-only: the
leftover-process cleanup reads /proc/<pid>/environ and warns, without cleaning, elsewhere.
The HEAD tree must contain evals/coverage_corpus.py (v1.3.0 does); otherwise pass --corpus.
Add --corpus <earlier out-dir>/digest_quality/corpus.json to replay a frozen corpus and
get byte-identical inputs across runs and machines.
Runtime: about 92 s for a full run (fresh corpus build, BASE, HEAD and the BASE repeat) as measured
on a 4-core Linux VM; other machines will differ.
Arm environment: os.environ minus every CTX_*, PYTHON*, XDG_* and GIT_* key, then PATH (with
dirname(sys.executable) prepended), PYTHONPATH=<arm src>, PYTHONDONTWRITEBYTECODE=1,
CTX_SEARCH_ENGINE=python, CTX_MAP_ENGINE=builtin, CTX_CODE_ENGINE=ast, and a fresh HOME,
CTX_STATE_HOME, XDG_{CONFIG,CACHE,DATA,STATE}_HOME and TMPDIR under a per-arm temp dir. The
runner deliberately adds TMPDIR and a per-run CTX_DQ_RUNNER_TOKEN (used to find leftover
processes). The corpus build gets the same cleaned environment (no PYTHONPATH), a fresh HOME,
CARGO_HOME, CTX_STATE_HOME and XDG_* under its temp dir, and RUSTUP_HOME pinned to the
operator's existing one (read-only) so cargo still finds its toolchain.
Outputs: <out-dir>/digest_quality/{base,head,base_repeat}.json (+ .digests.json),
corpus.json, compare.json and summary.json (no absolute machine paths: ctx files are recorded
relative to each arm's src, with each arm's ctx.__version__; the raw per-arm files keep them).
Notes: pytest runs as `python -m pytest` (the original probe used the venv's entry point), so
a freshly built corpus can differ from the probe's by sys.argv[0]/sys.path[0] details; frozen
corpora are unaffected. Needs Python 3.9+ at minimum (str.removesuffix, Path.is_relative_to).

Limits: needle recall is measured on uniform `frame NNNNNN ok` filler, so it describes the
test gate, not field recall. Needle and test-contract rows are exact and must reproduce to
the byte. Corpus rows are exact for a given corpus, but a freshly built corpus holds live
output (ps aux, pip list, cargo, pytest timings, temp paths) so absolute corpus bytes move
a little between machines; the base-to-head deltas are what carry over. tiktoken counts
wobble by about +-15 tokens run to run on the same tree (run ids and paths in the text) and
cl100k_base is a proxy, not Claude's tokenizer. The text/v1 profile is the only digest this
release changes, so 'identical' for the other profiles is expected, not a finding.
"""
import argparse
import hashlib
import io
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import uuid
from pathlib import Path

NAME = "digest_quality"
ARM_TIMEOUT_S = 1800
SUB_TIMEOUT_S = 120
BUILD_TIMEOUT_S = 900
MAX_CORPUS_ITEMS = 500
MULTS = (2, 10, 100)
POSITIONS = ("head", "middle", "tail")
KINDS = ("quiet", "signal", "trace")
STRESS = "stress-error-log"
TOKEN_ENV = "CTX_DQ_RUNNER_TOKEN"
TRACE = (
    "Traceback (most recent call last):",
    '  File "/app/svc.py", line 41, in f',
    "    return g(x)",
    '  File "/app/svc.py", line 17, in g',
    "    raise ValueError(x)",
    "ValueError: needle-{seed}",
)
_OMITTED = re.compile(r"omitted stdout:L(\d+)-L(\d+) \(([\d,]+) lines\)")
_RUN = re.compile(r"run:([0-9a-f]{12})")

# exception-line visibility check (crude substring check, adapted from the probe; not a headline).
# Each key is the EXACT corpus item name and maps to the needle looked for in that item's digest.
VIS_NEED = [
    ("pytest -q: 1 failing test, traceback depth 3", "ValueError: bad input 42"),
    ("pytest -q: 1 failing test, traceback depth 12", "ValueError: bad input 42"),
    ("pytest -q: 1 failing test, traceback depth 40", "ValueError: bad input 42"),
    ("pytest -q: 1 failing test, traceback depth 120", "ValueError: bad input 42"),
    ("pytest -q: 1 failing test, traceback depth 400", "ValueError: bad input 42"),
    ("pytest -q: 8 failing tests, depth 4 each", "KeyError"),
    ("pytest -q: 40 failing tests, depth 4 each", "KeyError"),
    ("pytest -q: 150 failing tests, depth 4 each", "KeyError"),
    ("pytest -q: chained exception (from)", "RuntimeError: config load failed"),
    ("pytest -q: RecursionError", "RecursionError"),
    ("pytest --tb=short: depth 40", "ValueError: bad input 42"),
    ("pytest --tb=native: depth 12", "ValueError: bad input 42"),
    ("python script crash, traceback depth 15 (stderr)", "ConnectionError: upstream refused after 14 hops"),
    ("python script crash, traceback depth 80 (stderr)", "ConnectionError: upstream refused after 79 hops"),
    ("python script crash, traceback depth 3 (stderr)", "ConnectionError: upstream refused after 2 hops"),
    ("python script crash, chained exception (stderr)", "RuntimeError: startup failed"),
    ("service log 3000 lines, traceback depth 6 in the middle", "KeyError: 'session_id'"),
    ("service log 3000 lines, traceback depth 30 in the middle", "KeyError: 'session_id'"),
    ("jest failure, 35-frame TypeError stack", "TypeError: Cannot read properties of undefined"),
    ("java stack trace with Caused by (50 frames)", "IllegalStateException: pool exhausted"),
]

# `python -c` programs run inside an arm's process tree (never put on PATH).
_REPLAY = ("import sys\n"
           "o, e, rc = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
           "sys.stdout.buffer.write(open(o, 'rb').read()); sys.stdout.buffer.flush()\n"
           "sys.stderr.buffer.write(open(e, 'rb').read()); sys.stderr.buffer.flush()\n"
           "sys.exit(rc)\n")
_RUN_WRAPPER = ("import json, sys\n"
                "spec = json.load(open(sys.argv[1]))\n"
                "import ctx.execution as ex\n"
                "orig = ex.capture_process\n"
                "REPLAY = spec['replay']\n"
                "def patched(popen_args, **kw):\n"
                "    if list(popen_args) != spec['argv']:\n"
                "        raise SystemExit('replay: unexpected spawn %r' % (popen_args,))\n"
                "    return orig([sys.executable, '-c', REPLAY, spec['o'], spec['e'], str(spec['rc'])], **kw)\n"
                "ex.capture_process = patched\n"
                "from ctx.cli import main\n"
                "raise SystemExit(main(['run', '--'] + spec['argv']))\n")


# ---------------------------------------------------------------------------------------------
# subprocess helpers (every child has a timeout; a timed-out child's process group is killed)
# ---------------------------------------------------------------------------------------------
def _killpg(pid):
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def sh(cmd, *, cwd=None, env=None, timeout=SUB_TIMEOUT_S):
    """Run cmd in its own session; its whole process group is killed on timeout, on a non-zero
    exit and on any exception. Raises subprocess.TimeoutExpired on timeout (see sh_step)."""
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, errors="replace", start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except BaseException:
        _killpg(p.pid)
        p.communicate()
        raise
    if p.returncode != 0:
        _killpg(p.pid)
    return out, err, p.returncode


def sh_step(step, cmd, *, timeout=SUB_TIMEOUT_S, **kw):
    """sh() with a TimeoutExpired converted into a SystemExit naming the step."""
    try:
        return sh(cmd, timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"step {step!r} timed out after {timeout}s") from None


def kill_leftovers(token):
    """Kill any process still carrying this run's unique token in its environment (Linux)."""
    proc = Path("/proc")
    if not proc.is_dir():
        print("warning: /proc not available (Linux only); leftover child processes were not cleaned up",
              file=sys.stderr)
        return
    needle = f"{TOKEN_ENV}={token}".encode()
    me = os.getpid()
    for entry in list(proc.iterdir())[:20000]:
        if not entry.name.isdigit() or int(entry.name) == me:
            continue
        try:
            if needle in (entry / "environ").read_bytes().split(b"\0"):
                os.kill(int(entry.name), signal.SIGKILL)
        except (OSError, ValueError):
            continue


_DROP_PREFIXES = ("CTX_", "PYTHON", "XDG_", "GIT_")


def clean_env():
    """os.environ minus every CTX_*, PYTHON*, XDG_* and GIT_* key; PATH gets dirname(sys.executable)
    prepended when that is non-empty."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(_DROP_PREFIXES)}
    exe_dir = os.path.dirname(sys.executable)
    if exe_dir:
        env["PATH"] = exe_dir + os.pathsep + env.get("PATH", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def isolated_dirs(root):
    """Create fresh HOME/state/XDG dirs under root; returns the env entries pointing at them."""
    env = {}
    for sub in ("home", "state", "xdg-config", "xdg-cache", "xdg-data", "xdg-state"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(root / "home")
    env["CTX_STATE_HOME"] = str(root / "state")
    env["XDG_CONFIG_HOME"] = str(root / "xdg-config")
    env["XDG_CACHE_HOME"] = str(root / "xdg-cache")
    env["XDG_DATA_HOME"] = str(root / "xdg-data")
    env["XDG_STATE_HOME"] = str(root / "xdg-state")
    return env


def child_env(token, *, extra=None):
    env = clean_env()
    env[TOKEN_ENV] = token
    if extra:
        env.update(extra)
    return env


# ---------------------------------------------------------------------------------------------
# corpus construction (parent; stdlib only; HEAD's coverage corpus runs in a subprocess)
# ---------------------------------------------------------------------------------------------
_COVERAGE_GEN = textwrap.dedent("""
    import sys, json, pathlib
    sys.path.insert(0, sys.argv[1])
    import coverage_corpus as cc
    work = pathlib.Path(sys.argv[2])
    out = []
    for c in cc.live_corpora(work) + cc.replay_corpora():
        out.append(dict(name=c.name, family=c.family, argv=c.argv, stdout=c.text, stderr='',
                        exit_code=c.exit_code, source='coverage_corpus/' + c.source))
    print(json.dumps(out))
""")


def build_corpus(head_src, work, token):
    evals = head_src.parent / "evals"
    if not (evals / "coverage_corpus.py").is_file():
        raise SystemExit(f"coverage corpus not found: {evals / 'coverage_corpus.py'}")
    # fresh HOME / CARGO_HOME / CTX_STATE_HOME / XDG_* under the temp work dir: cargo, pip and
    # pytest never touch the operator's real home. rustup finds its toolchains through RUSTUP_HOME
    # (read only), which is pinned to the operator's before HOME changes.
    iso = isolated_dirs(work / "build-home")
    iso["CARGO_HOME"] = str(work / "build-home" / "cargo")
    rustup = os.environ.get("RUSTUP_HOME") or str(Path.home() / ".rustup")
    if Path(rustup).is_dir():
        iso["RUSTUP_HOME"] = rustup
    env = child_env(token, extra={"PYTHONPATH": str(head_src), **iso})
    gen_work = work / "cc-gen"
    gen_work.mkdir()
    out, err, rc = sh_step("coverage corpus generation",
                           [sys.executable, "-c", _COVERAGE_GEN, str(evals), str(gen_work)],
                           cwd=str(gen_work), env=env, timeout=BUILD_TIMEOUT_S)
    if rc:
        raise SystemExit("coverage corpus generation failed:\n" + err[-2000:])
    items = json.loads(out)

    benv = child_env(token, extra=iso)
    pyt = [sys.executable, "-m", "pytest"]
    pv_out, pv_err, pv_rc = sh_step("pytest --version", pyt + ["--version"], env=benv)
    pytest_version = (pv_out + pv_err).strip().replace("pytest ", "") if pv_rc == 0 else None
    pwork = work / "pytest-work"
    pwork.mkdir()

    def chain(depth, exc="ValueError", msg="bad input 42"):
        lines = ["import pytest", ""]
        for i in range(depth):
            callee = f"level_{i + 1}(x)" if i + 1 < depth else f"raise {exc}('{msg}')"
            lines += [f"def level_{i}(x):", f"    y = x + {i}", f"    return {callee}" if i + 1 < depth
                      else f"    {callee}", ""]
        lines += ["def test_deep():", "    level_0(1)", ""]
        return "\n".join(lines)

    def many(n, depth=4):
        lines = ["def helper(x, d):", "    if d == 0:", "        raise KeyError(f'missing-{x}')",
                 "    return helper(x, d - 1)", ""]
        for i in range(n):
            lines += [f"def test_case_{i:03}():", f"    helper({i}, {depth})", ""]
        return "\n".join(lines)

    def mixed(n_pass, n_fail):
        lines = ["def check(i):", "    assert i % 7 != 3, f'case {i} hit the bad residue'", ""]
        for i in range(n_pass):
            lines += [f"def test_ok_{i:03}():", "    assert True", ""]
        for i in range(n_fail):
            lines += [f"def test_bad_{i:03}():", f"    check({7 * i + 3})", ""]
        return "\n".join(lines)

    chained = textwrap.dedent("""\
        def inner():
            return {}['k']

        def outer():
            try:
                inner()
            except KeyError as e:
                raise RuntimeError('config load failed') from e

        def test_chain():
            outer()
        """)
    recursion = textwrap.dedent("""\
        def f(n):
            return f(n + 1)

        def test_recursion():
            f(0)
        """)
    assertcmp = textwrap.dedent("""\
        def test_dict_compare():
            a = {f'k{i}': i for i in range(40)}
            b = dict(a); b['k17'] = -1; b['k33'] = None
            assert a == b

        def test_list_compare():
            assert [str(i) for i in range(30)] == [str(i) for i in range(29)] + ['x']
        """)
    variants = [
        ("pytest -q: 1 failing test, traceback depth 3", "test_d3.py", chain(3), [], "pytest-failure"),
        ("pytest -q: 1 failing test, traceback depth 12", "test_d12.py", chain(12), [], "pytest-failure"),
        ("pytest -q: 1 failing test, traceback depth 40", "test_d40.py", chain(40), [], "pytest-failure"),
        ("pytest -q: 1 failing test, traceback depth 120", "test_d120.py", chain(120), [], "pytest-failure"),
        ("pytest -q: 1 failing test, traceback depth 400", "test_d400.py", chain(400), [], "pytest-failure"),
        ("pytest -q: 8 failing tests, depth 4 each", "test_m8.py", many(8), [], "pytest-failure"),
        ("pytest -q: 40 failing tests, depth 4 each", "test_m40.py", many(40), [], "pytest-failure"),
        ("pytest -q: 150 failing tests, depth 4 each", "test_m150.py", many(150), [], "pytest-failure"),
        ("pytest -q: 400 tests, 60 failing (assert msgs)", "test_mix.py", mixed(340, 60), [], "pytest-failure"),
        ("pytest -q: chained exception (from)", "test_chain.py", chained, [], "pytest-failure"),
        ("pytest -q: RecursionError", "test_rec.py", recursion, [], "pytest-failure"),
        ("pytest -q: dict/list assert diff", "test_cmp.py", assertcmp, [], "pytest-failure"),
        ("pytest --tb=short: depth 40", "test_d40s.py", chain(40), ["--tb=short"], "pytest-failure"),
        ("pytest --tb=native: depth 12", "test_d12n.py", chain(12), ["--tb=native"], "pytest-failure"),
        ("pytest --tb=line: 150 failing", "test_m150l.py", many(150), ["--tb=line"], "pytest-failure"),
        ("pytest -v: 300 tests all passing (control)", "test_pass.py",
         "\n".join(f"def test_p_{i:03}():\n    assert {i} == {i}\n" for i in range(300)), ["-v"], "control-pass"),
    ]
    skipped = []
    for name, fname, src, extra, fam in variants:
        if pytest_version is None:
            skipped.append(name)
            continue
        d = pwork / fname.removesuffix(".py")
        d.mkdir()
        (d / fname).write_text(src, encoding="utf-8")
        argv = ["pytest", "-p", "no:cacheprovider"] + (["-q"] if "-v" not in extra else []) + extra
        o, e, rc = sh_step(f"pytest corpus item {name!r}", pyt + argv[1:] + [fname], cwd=str(d), env=benv)
        items.append(dict(name=name, family=fam, argv=argv + [fname], stdout=o, stderr=e,
                          exit_code=rc, source=f"live(pytest {pytest_version})"))

    # plain python crash tracebacks on stderr, progress chatter on stdout
    for depth in (3, 15, 80):
        d = pwork / f"crash{depth}"
        d.mkdir()
        body = ["import sys", ""]
        for i in range(depth):
            body += [f"def f{i}(x):", f"    return f{i + 1}(x + 1)" if i + 1 < depth
                     else "    raise ConnectionError(f'upstream refused after {x} hops')", ""]
        body += ["for i in range(120):", "    print(f'processed batch {i:04d} ok')", "f0(0)", ""]
        (d / "job.py").write_text("\n".join(body), encoding="utf-8")
        o, e, rc = sh_step(f"python crash script depth {depth}", [sys.executable, "job.py"], cwd=str(d),
                           env=benv)
        items.append(dict(name=f"python script crash, traceback depth {depth} (stderr)", family="python-traceback",
                          argv=["python", "job.py"], stdout=o, stderr=e, exit_code=rc, source="live(python)"))
    d = pwork / "crashchain"
    d.mkdir()
    (d / "job.py").write_text(textwrap.dedent("""\
        def load():
            return int('x1')
        def run():
            try:
                load()
            except ValueError as e:
                raise RuntimeError('startup failed') from e
        for i in range(60):
            print(f'step {i} ok')
        run()
        """), encoding="utf-8")
    o, e, rc = sh_step("python crash script (chained)", [sys.executable, "job.py"], cwd=str(d), env=benv)
    items.append(dict(name="python script crash, chained exception (stderr)", family="python-traceback",
                      argv=["python", "job.py"], stdout=o, stderr=e, exit_code=rc, source="live(python)"))

    # a traceback in the middle of a long application log
    for depth, total in ((6, 3000), (30, 3000)):
        log = [f"2026-12-05T09:{(i // 60) % 60:02d}:{i % 60:02d}Z INFO worker handled request {i:05d} in {i % 40 + 3}ms"
               for i in range(total)]
        tb = ["Traceback (most recent call last):"]
        for k in range(depth):
            tb += [f'  File "/srv/app/handlers/h{k}.py", line {20 + k}, in handle_{k}', f"    return handle_{k + 1}(req)"]
        tb += ["KeyError: 'session_id'"]
        mid = total // 2
        log[mid:mid] = tb
        items.append(dict(name=f"service log 3000 lines, traceback depth {depth} in the middle", family="python-traceback",
                          argv=["cat", "service.log"], stdout="\n".join(log) + "\n", stderr="", exit_code=0,
                          source="synthetic"))

    # node / jvm style traces (fixtures shaped like the real thing)
    node = ["> app@1.0.0 test", "> jest", ""] + ["PASS src/mod%02d.test.js" % i for i in range(30)] + [
        "FAIL src/cart.test.js", "  * cart > totals", "",
        "    TypeError: Cannot read properties of undefined (reading 'price')", ""]
    node += [f"      at Object.<anonymous> (src/cart.js:{40 + i}:{10 + i})" for i in range(35)]
    node += ["", "Test Suites: 1 failed, 30 passed, 31 total", "Tests:       1 failed, 212 passed, 213 total"]
    items.append(dict(name="jest failure, 35-frame TypeError stack", family="node-traceback", argv=["npx", "jest"],
                      stdout="\n".join(node) + "\n", stderr="", exit_code=1, source="replay"))
    jvm = ["Exception in thread \"main\" java.lang.IllegalStateException: pool exhausted"]
    jvm += [f"\tat com.example.pool.Worker.step{i}(Worker.java:{100 + i})" for i in range(30)]
    jvm += ["Caused by: java.io.IOException: connection reset"]
    jvm += [f"\tat java.base/java.net.Socket.read{i}(Socket.java:{200 + i})" for i in range(20)]
    items.append(dict(name="java stack trace with Caused by (50 frames)", family="jvm-traceback",
                      argv=["java", "-jar", "app.jar"], stdout="booting\n" * 20, stderr="\n".join(jvm) + "\n",
                      exit_code=1, source="replay"))

    # stress: logs full of `<Name>Error: ...` lines that were weak signal before the change
    host = lambda i: f"svc-{i % 37}.internal"  # noqa: E731
    retry = []
    for i in range(400):
        retry.append(f"2026-12-05T10:{i // 60:02d}:{i % 60:02d}Z INFO retry attempt {i} against {host(i)}")
        if i % 3 == 0:
            retry.append(f"urllib3.exceptions.ReadTimeoutError: HTTPSConnectionPool(host='{host(i)}', port=443): "
                         f"Read timed out. (read timeout={i % 9 + 1})")
    items.append(dict(name="stress: retry log, 134 distinct <Name>Error lines in 534", family=STRESS,
                      argv=["tail", "-n", "600", "worker.log"], stdout="\n".join(retry) + "\n", stderr="",
                      exit_code=0, source="synthetic"))
    same = [("ConnectionError: upstream refused" if i % 2 else f"frame {i:04d} ok") for i in range(500)]
    items.append(dict(name="stress: 250 identical ConnectionError lines in 500", family=STRESS,
                      argv=["tail", "-n", "500", "worker.log"], stdout="\n".join(same) + "\n", stderr="",
                      exit_code=0, source="synthetic"))
    pyerr = []
    for i in range(300):
        pyerr.append(f"E       ValueError: row {i} invalid: {'x' * (i % 17)}")
        pyerr.append(f"        tests/test_rows.py:{10 + i}: ")
    items.append(dict(name="stress: 300 distinct pytest-gutter `E   ValueError:` lines", family=STRESS,
                      argv=["cat", "pytest-rerun.txt"], stdout="\n".join(pyerr) + "\n", stderr="",
                      exit_code=0, source="synthetic"))
    return items, {"pytest_version": pytest_version, "pytest_variants_skipped": skipped}


# ---------------------------------------------------------------------------------------------
# worker: one arm, in a process whose PYTHONPATH is that arm's src
# ---------------------------------------------------------------------------------------------
def worker(src, raw_out, work_dir, corpus_path, git):
    SRC = str(Path(src).resolve())
    sys.path.insert(0, SRC)
    import ctx
    if not Path(ctx.__file__).resolve().is_relative_to(SRC):
        raise RuntimeError(f"worker imported ctx from {ctx.__file__}, outside {SRC}")
    from ctx import hook
    from ctx.textutil import estimate_tokens

    TMP = Path(work_dir)

    def _cap():
        return hook._MAX_TOOL_OUTPUT_BYTES_DEFAULT

    def build(mult, position, kind, *, utf8=False):
        seed = f"{mult}-{position}-{kind}"
        if utf8:
            def filler(i):
                return f"é漢字 frame {i:06d} ok"
        else:
            def filler(i):
                return f"frame {i:06d} ok"
        width = len(filler(1).encode("utf-8")) + 1
        n = _cap() * mult // width
        lines = [filler(i) for i in range(1, n + 1)]
        span = len(TRACE) if kind == "trace" else 1
        first = {"head": 2, "middle": n // 2, "tail": n - span}[position]
        if kind == "quiet":
            planted = [f"ZZNEEDLE-{seed}"]
        elif kind == "signal":
            planted = [f"ERROR: needle-{seed}"]
        else:
            planted = [t.format(seed=seed) for t in TRACE]
        lines[first - 1:first - 1 + span] = planted
        text = "\n".join(lines) + "\n"
        return text, {"n": n, "first": first, "needles": planted, "lines": list(range(first, first + span))}

    def setup_ws(root):
        ws = root / "proj"
        ws.mkdir(parents=True)
        (ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
        _o, e, rc = sh_step("git init (workspace)", [git, "init", "-q", "."], cwd=str(ws))
        if rc:
            raise RuntimeError(f"git init failed in {ws}: {e[-500:]}")
        return ws

    def set_state(root):
        os.environ["HOME"] = str(root / "home")
        os.environ["CTX_STATE_HOME"] = str(root / "state")
        os.environ.pop("CTX_CONVERSATION_ID", None)
        os.environ.pop("CTX_TURN_ID", None)

    def run_post_raw(ws, payload_extra, stdout_text, stderr_text=""):
        payload = {"tool_name": "Bash", "cwd": str(ws),
                   "tool_response": {"stdout": stdout_text, "stderr": stderr_text}, **payload_extra}
        stdin, stdout = sys.stdin, sys.stdout
        sys.stdin = io.StringIO(json.dumps(payload))
        sys.stdout = io.StringIO()
        try:
            hook.main_post_tool_use("claude-code")
            out = sys.stdout.getvalue()
        finally:
            sys.stdin, sys.stdout = stdin, stdout
        return json.loads(out)

    def digest_of(result):
        uto = result["hookSpecificOutput"]["updatedToolOutput"]
        if not (isinstance(uto, dict) and uto.get("stderr") == ""):
            raise RuntimeError(f"hook returned an unexpected updatedToolOutput shape: {type(uto).__name__}")
        return uto["stdout"]

    def stored_and_window(ws, digest, line):
        from ctx.retrieval import Selector, get
        from ctx.store import Store
        from ctx.workspace import resolve_workspace
        rid = _RUN.search(digest)[1]
        wsp = resolve_workspace(str(ws))
        store = Store(wsp.workspace_id)
        try:
            manifest = store.get_manifest(rid)
            blob = store.get_blob(str(manifest["streams"]["stdout"]["blob"]).removeprefix("sha256:"))
            window = get(store, wsp, f"run:{rid}#stdout", Selector(lines=(max(1, line - 1), line + 1)))
        finally:
            store.close()
        return rid, blob, window

    def contract_check(ws, c, position, kind):
        """Port of tests/test_digest_needles.py::_check; asserts become a recorded first failure."""
        digest, text = c["digest"], c["text"]
        n_bytes = len(text.encode("utf-8"))
        fails = []
        out_bytes = len(digest.encode("utf-8"))
        if not (out_bytes < _cap() and out_bytes * 4 < n_bytes):
            fails.append("bounded")
        exact = {"quiet": position != "middle", "signal": True, "trace": True}[kind]
        shown = [f"L{ln}: {t}" for ln, t in zip(c["lines"], c["needles"])]
        if kind == "trace":
            shown = shown[:2] + shown[-1:]
        handle_ok = True
        if exact:
            for s in shown:
                if s not in digest:
                    fails.append(f"missing: {s}")
                    break
        else:
            needle = c["needles"][0]
            if needle in digest:
                fails.append("needle shown unexpectedly")
            m = _OMITTED.search(digest)
            if not m:
                fails.append("no omitted span")
                handle_ok = False
            else:
                a, b, count = int(m[1]), int(m[2]), int(m[3].replace(",", ""))
                if not (count == b - a + 1 and a <= c["first"] <= b):
                    fails.append("span does not contain needle")
                heads = [int(x) for x in re.findall(r"^\s+head stdout:L(\d+):", digest, re.M)]
                tails = [int(x) for x in re.findall(r"^\s+tail stdout:L(\d+):", digest, re.M)]
                if not (heads == list(range(1, a)) and len(heads) >= 1):
                    fails.append("head does not tile")
                if not (tails == list(range(b + 1, c["n"] + 1)) and len(tails) >= 1):
                    fails.append("tail does not tile")
                rid = _RUN.search(digest)[1]
                handle_ok = f"ctx get run:{rid}#stdout --lines {a}:{b}" in digest
                if not handle_ok:
                    fails.append("no handle")
        rid, blob, window = stored_and_window(ws, digest, c["first"])
        roundtrip = blob == text.encode("utf-8")
        body = window.splitlines()[2:]
        lo = max(1, c["first"] - 1)
        try:
            line_ok = body[c["first"] - lo] == f"L{c['first']}: {c['needles'][0]}"
        except IndexError:
            line_ok = False
        if not roundtrip:
            fails.append("roundtrip")
        if not line_ok:
            fails.append("ctx get --lines wrong")
        survived = all(s in digest for s in shown)
        return dict(contract_pass=not fails, first_failure=(fails[0] if fails else None), exact=exact,
                    handle_ok=handle_ok, roundtrip=roundtrip, line_readback=line_ok, survived=survived)

    def classify_line(digest, ln, text):
        """shown | addressed | lost for one planted line. addressed = an `omitted stdout:La-Lb` span
        containing ln AND the exact `ctx get run:<id>#stdout --lines a:b` handle for that span."""
        if f"L{ln}: {text}" in digest:
            return "shown"
        rid = _RUN.search(digest)[1]
        for m in _OMITTED.finditer(digest):
            a, b = int(m[1]), int(m[2])
            if a <= ln <= b and f"ctx get run:{rid}#stdout --lines {a}:{b}" in digest:
                return "addressed"
        return "lost"

    def needles_section():
        root = TMP / "needles"
        set_state(root)
        ws = setup_ws(root)
        cache, cells, needle_digests = {}, [], {}
        for mult in MULTS:
            for kind in KINDS:
                for position in POSITIONS:
                    text, info = build(mult, position, kind)
                    digest = digest_of(run_post_raw(ws, {}, text))
                    c = {"text": text, "digest": digest, **info}
                    cache[(mult, position, kind)] = c
                    needle_digests[f"{mult}x/{position}/{kind}"] = digest
                    chk = contract_check(ws, c, position, kind)
                    per_line = [classify_line(digest, ln, t) for ln, t in zip(c["lines"], c["needles"])]
                    decisive = per_line[-1]
                    cells.append(dict(mult=mult, position=position, kind=kind, n_lines=info["n"],
                                      input_bytes=len(text.encode()), digest_bytes=len(digest.encode()),
                                      digest_tokens_est=estimate_tokens(len(digest.encode())),
                                      decisive_line=decisive, per_line=per_line,
                                      decisive_reachable=decisive in ("shown", "addressed"),
                                      lines_shown=sum(1 for x in per_line if x == "shown"),
                                      lines_planted=len(per_line), **chk))
        # determinism: same state home (byte identical) + fresh state home (run-id masked)
        det_same = det_fresh = True
        det_cases = [(2, p, k) for p in POSITIONS for k in KINDS]
        for cs in det_cases:
            if digest_of(run_post_raw(ws, {}, build(*cs)[0])) != cache[cs]["digest"]:
                det_same = False
        root2 = TMP / "needles2"
        set_state(root2)
        ws2 = setup_ws(root2)
        mask = lambda d: _RUN.sub("run:<id>", d)  # noqa: E731
        for cs in det_cases:
            if mask(digest_of(run_post_raw(ws2, {}, build(*cs)[0]))) != mask(cache[cs]["digest"]):
                det_fresh = False
        # extra: multibyte filler + one long line straddling the cap
        set_state(TMP / "needles3")
        ws3 = setup_ws(TMP / "needles3")
        extra = {}
        text, info = build(2, "middle", "signal", utf8=True)
        d = digest_of(run_post_raw(ws3, {}, text))
        ok = f"L{info['first']}: ERROR: needle-2-middle-signal" in d and "�" not in d
        _r, blob, _w = stored_and_window(ws3, d, info["first"])
        extra["multibyte_filler_signal_shown_and_stored"] = bool(ok and blob == text.encode())
        cap = _cap()
        t2 = "a" * (cap - 1) + "漢" + "é" * ((3 * cap - cap - 4) // 2) + "b" * 4
        d2 = digest_of(run_post_raw(ws3, {}, t2))
        _r, blob2, _w = stored_and_window(ws3, d2, 1)
        extra["single_long_line_utf8_safe_bounded_stored"] = bool(
            "�" not in d2 and len(d2.encode()) < cap and blob2 == t2.encode())
        agg = {}
        for kind in KINDS:
            cs = [c for c in cells if c["kind"] == kind]
            agg[kind] = dict(
                cells=len(cs),
                decisive_shown=sum(c["decisive_line"] == "shown" for c in cs),
                decisive_addressed=sum(c["decisive_line"] == "addressed" for c in cs),
                decisive_lost=sum(c["decisive_line"] == "lost" for c in cs),
                all_planted_lines_shown=sum(c["lines_shown"] == c["lines_planted"] for c in cs),
                planted_lines_shown=sum(c["lines_shown"] for c in cs),
                planted_lines_total=sum(c["lines_planted"] for c in cs),
                test_contract_pass=sum(c["contract_pass"] for c in cs),
                roundtrip=sum(c["roundtrip"] for c in cs),
                digest_bytes_total=sum(c["digest_bytes"] for c in cs),
                digest_bytes_max=max(c["digest_bytes"] for c in cs),
                digest_tokens_est_total=sum(c["digest_tokens_est"] for c in cs))
        agg["ALL"] = dict(
            cells=len(cells),
            decisive_shown=sum(c["decisive_line"] == "shown" for c in cells),
            decisive_addressed=sum(c["decisive_line"] == "addressed" for c in cells),
            decisive_lost=sum(c["decisive_line"] == "lost" for c in cells),
            test_contract_pass=sum(c["contract_pass"] for c in cells),
            roundtrip=sum(c["roundtrip"] for c in cells),
            digest_bytes_total=sum(c["digest_bytes"] for c in cells),
            digest_bytes_max=max(c["digest_bytes"] for c in cells),
            digest_tokens_est_total=sum(c["digest_tokens_est"] for c in cells))
        sec = dict(cap_bytes=_cap(), cells=cells, aggregate=agg, deterministic_same_state=det_same,
                   deterministic_fresh_state_masked=det_fresh, extra=extra)
        return sec, needle_digests

    def corpus_section():
        with open(corpus_path, encoding="utf-8") as f:
            items = json.load(f)[:MAX_CORPUS_ITEMS]
        work = TMP / "corpus"
        set_state(work)
        ws_hook = setup_ws(work / "hookws")
        ws_run_root = work / "runws"
        ws_run_root.mkdir(parents=True)
        replay_root = work / "replay"
        replay_root.mkdir()
        results, digests = [], {}
        env_base = dict(os.environ)
        env_base["PYTHONPATH"] = SRC
        for idx, it in enumerate(items):
            text_out, text_err = it["stdout"], it["stderr"]
            raw_bytes = len(text_out.encode()) + len(text_err.encode())
            rec = dict(idx=idx, name=it["name"], family=it["family"], source=it["source"],
                       exit_code=it["exit_code"], raw_bytes=raw_bytes)
            # (a) the real `ctx run` CLI; the spawn is replaced by a replay of the frozen bytes
            ws = ws_run_root / f"i{idx:02d}"
            ws.mkdir()
            sh_step(f"ctx init (corpus item {idx})", [sys.executable, "-m", "ctx", "init"], cwd=str(ws),
                    env=env_base)
            rdir = replay_root / f"i{idx:02d}"
            rdir.mkdir()
            (rdir / "o.bin").write_bytes(text_out.encode("utf-8"))
            (rdir / "e.bin").write_bytes(text_err.encode("utf-8"))
            (rdir / "spec.json").write_text(json.dumps(
                dict(argv=it["argv"], o=str(rdir / "o.bin"), e=str(rdir / "e.bin"), rc=it["exit_code"],
                     replay=_REPLAY)), encoding="utf-8")
            d_run, p_err, p_rc = sh_step(f"ctx run (corpus item {idx})",
                                         [sys.executable, "-c", _RUN_WRAPPER, str(rdir / "spec.json")],
                                         cwd=str(ws), env=env_base)
            if "[ctx run:" not in d_run:
                raise SystemExit(f"ctx run produced no digest for corpus item {idx} ({it['name']}): "
                                 f"rc={p_rc} stderr={p_err[-800:]!r}")
            m = re.search(r"profile=(\S+)\]", d_run)
            rec["run"] = dict(bytes=len(d_run.encode()), tokens_est=estimate_tokens(len(d_run.encode())),
                              profile=m.group(1) if m else "?", rc=p_rc)
            # (b) the real PostToolUse hook (Bash). Under-budget results pass through untouched.
            res = run_post_raw(ws_hook, {"tool_input": {"command": " ".join(it["argv"])}}, text_out, text_err)
            hso = res.get("hookSpecificOutput", {}) or {}
            uto = hso.get("updatedToolOutput")
            if isinstance(uto, dict):
                d_hook = uto.get("stdout", "") + ("\n" + uto["stderr"] if uto.get("stderr") else "")
                rewritten = True
            elif isinstance(uto, str):
                d_hook, rewritten = uto, True
            else:
                d_hook, rewritten = text_out + text_err, False
            add_ctx = hso.get("additionalContext") or ""
            sent = d_hook + (("\n" + add_ctx) if add_ctx and rewritten else "")
            m2 = re.search(r"profile=(\S+)\]", d_hook)
            rec["hook"] = dict(rewritten=rewritten, bytes=len(sent.encode()),
                               tokens_est=estimate_tokens(len(sent.encode())), profile=m2.group(1) if m2 else None)
            results.append(rec)
            digests[str(idx)] = dict(family=it["family"], run=d_run, hook=sent)
        return results, digests

    def summarize(results):
        out = {}
        for path in ("run", "hook"):
            fam = {}
            for r in results:
                f = fam.setdefault(r["family"], dict(items=0, raw_bytes=0, bytes=0, tokens_est=0))
                f["items"] += 1
                f["raw_bytes"] += r["raw_bytes"]
                f["bytes"] += r[path]["bytes"]
                f["tokens_est"] += r[path]["tokens_est"]
            tot = dict(items=len(results), raw_bytes=sum(r["raw_bytes"] for r in results),
                       bytes=sum(r[path]["bytes"] for r in results),
                       tokens_est=sum(r[path]["tokens_est"] for r in results))
            out[path] = dict(total=tot, by_family=fam)
        return out

    nd, needle_digests = needles_section()
    results, digests = corpus_section()
    out = dict(ctx_file=ctx.__file__, ctx_version=getattr(ctx, "__version__", None), needles=nd, corpus=results,
               corpus_summary=summarize(results))
    with open(raw_out, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    with open(raw_out + ".digests.json", "w", encoding="utf-8") as f:
        json.dump(dict(needles=needle_digests, corpus=digests), f)
    print("ok", raw_out)


def count_tokens(paths):
    """Runs in its own subprocess (no ctx): tiktoken cl100k_base token totals for digest files."""
    import tiktoken
    enc = tiktoken.get_encoding("cl100k_base")
    tok = lambda s: len(enc.encode(s, disallowed_special=()))  # noqa: E731
    out = {}
    for p in paths:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        corpus = d["corpus"]
        out[p] = dict(
            needles=sum(tok(v) for v in d["needles"].values()),
            needles_trace=sum(tok(v) for k, v in d["needles"].items() if k.endswith("/trace")),
            run=sum(tok(v["run"]) for v in corpus.values()),
            hook=sum(tok(v["hook"]) for v in corpus.values()),
            run_ex_stress=sum(tok(v["run"]) for v in corpus.values() if v["family"] != STRESS),
            hook_ex_stress=sum(tok(v["hook"]) for v in corpus.values() if v["family"] != STRESS))
    print(json.dumps(out))


# ---------------------------------------------------------------------------------------------
# parent: orchestration, rows, summary
# ---------------------------------------------------------------------------------------------
def run_arm(arm, src, out_dir, corpus_file, git, token):
    src = str(Path(src).resolve())
    tmp = Path(tempfile.mkdtemp(prefix=f"dq-{arm}-"))
    try:
        (tmp / "work").mkdir()
        env = clean_env()
        env.update({
            "PYTHONPATH": src,
            "PYTHONDONTWRITEBYTECODE": "1",
            "CTX_SEARCH_ENGINE": "python", "CTX_MAP_ENGINE": "builtin", "CTX_CODE_ENGINE": "ast",
            **isolated_dirs(tmp),
            "TMPDIR": str(tmp), TOKEN_ENV: token,
        })
        raw = out_dir / f"{arm}.json"
        o, e, rc = sh_step(f"{arm} worker", [sys.executable, str(Path(__file__).resolve()), "--worker",
                                             "--src", src, "--raw-out", str(raw), "--work-dir",
                                             str(tmp / "work"), "--corpus", str(corpus_file), "--git", git],
                           cwd=str(tmp), env=env, timeout=ARM_TIMEOUT_S)
        if rc != 0:
            raise SystemExit(f"{arm} worker failed ({rc}):\n{o[-1500:]}\n{e[-3000:]}")
        with open(raw, encoding="utf-8") as f:
            data = json.load(f)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    ctx_file = Path(data["ctx_file"]).resolve()
    if not ctx_file.is_relative_to(src):
        raise RuntimeError(f"{arm}: ctx was imported from {data['ctx_file']}, outside {src}")
    data["ctx_file_rel"] = ctx_file.relative_to(src).as_posix()
    return data


def environment(tmpbase, load_before, load_after, git):
    env = {"python": sys.version.split()[0] + " " + platform.python_implementation(),
           "git": None, "cpu_count": os.cpu_count(), "platform": platform.platform(),
           "tmp_fs_type": None, "load_avg_before": load_before, "load_avg_after": load_after}
    if git:
        env["git"] = sh_step("git --version", [git, "--version"], timeout=30)[0].strip()
    st = shutil.which("stat")
    if st:
        env["tmp_fs_type"] = sh_step("stat -f", [st, "-f", "-c", "%T", tmpbase], timeout=30)[0].strip() or None
    return env


def mask(s):
    return _RUN.sub("run:<id>", s)


def vis_counts(corpus, digests, skipped=()):
    """Count needle hits per path. Every VIS_NEED key must match exactly one corpus item (by exact
    name), except keys whose pytest variant was skipped at corpus build. Returns (hits, total, map)."""
    hit = {"run": 0, "hook": 0}
    total = 0
    mapping = []
    by_name = {}
    for rec in corpus:
        by_name.setdefault(rec["name"], []).append(rec)
    for key, needle in VIS_NEED:
        recs = by_name.get(key, [])
        if len(recs) != 1:
            if not recs and key in skipped:
                continue
            raise RuntimeError(f"visibility key {key!r} matches {len(recs)} corpus items, expected exactly 1")
        d = digests["corpus"][str(recs[0]["idx"])]
        total += 1
        row = {"item": key, "idx": recs[0]["idx"], "needle": needle}
        for path in ("run", "hook"):
            ok = needle in d[path]
            hit[path] += ok
            row[path] = bool(ok)
        mapping.append(row)
    return hit, total, mapping


def fmt_change(b, h, *, pct=True):
    if b == h:
        return "unchanged"
    d = h - b
    s = f"{d:+,}"
    if pct and b:
        s += f" ({d / b * 100:+.1f}%)"
    return s


def build_rows(base, head, bd, hd, tok, base2=None, bd2=None, skipped=()):
    rows = []

    def add(name, unit, b, h, change=None, pct=True):
        if change is None:
            change = fmt_change(b, h, pct=pct) if isinstance(b, (int, float)) and isinstance(h, (int, float)) else (
                "unchanged" if b == h else "changed")
        rows.append(dict(name=name, unit=unit, base=b, head=h, change=change))

    n_cells = len(MULTS) * len(POSITIONS) * len(KINDS)
    n_kind = len(MULTS) * len(POSITIONS)
    bn, hn = base["needles"], head["needles"]
    ba, ha = bn["aggregate"], hn["aggregate"]
    add("Needle test-contract (HEAD's own assertions), all kinds", f"cells passing of {n_cells}",
        ba["ALL"]["test_contract_pass"], ha["ALL"]["test_contract_pass"], pct=False)
    for k in KINDS:
        add(f"Needle test-contract, {k} cells", f"cells passing of {n_kind}",
            ba[k]["test_contract_pass"], ha[k]["test_contract_pass"], pct=False)
    add("Needle decisive line shown verbatim with its real L<n> (all kinds)", f"cells of {n_cells}",
        ba["ALL"]["decisive_shown"], ha["ALL"]["decisive_shown"], pct=False)
    add("Needle decisive line addressed by omitted-span handle (all kinds)", f"cells of {n_cells}",
        ba["ALL"]["decisive_addressed"], ha["ALL"]["decisive_addressed"], pct=False)
    add("Needle decisive line lost (neither shown nor addressed)", f"cells of {n_cells}",
        ba["ALL"]["decisive_lost"], ha["ALL"]["decisive_lost"], pct=False)
    add("Traceback needle: exception line (`ValueError: needle-..`) shown", f"cells of {n_kind}",
        ba["trace"]["decisive_shown"], ha["trace"]["decisive_shown"], pct=False)
    add("Traceback needle: exception line addressed", f"cells of {n_kind}",
        ba["trace"]["decisive_addressed"], ha["trace"]["decisive_addressed"], pct=False)
    add("Traceback needle: exception line lost", f"cells of {n_kind}",
        ba["trace"]["decisive_lost"], ha["trace"]["decisive_lost"], pct=False)
    add(f"Traceback needle: planted traceback lines visible ({len(TRACE)} lines x {n_kind} cells = {len(TRACE) * n_kind})", "lines",
        ba["trace"]["planted_lines_shown"], ha["trace"]["planted_lines_shown"], pct=False)
    add("Quiet needle recall: shown verbatim", f"cells of {n_kind}",
        ba["quiet"]["decisive_shown"], ha["quiet"]["decisive_shown"], pct=False)
    add("Quiet needle recall: addressed by handle", f"cells of {n_kind}",
        ba["quiet"]["decisive_addressed"], ha["quiet"]["decisive_addressed"], pct=False)
    add("Signal needle recall: shown verbatim", f"cells of {n_kind}",
        ba["signal"]["decisive_shown"], ha["signal"]["decisive_shown"], pct=False)
    add("Stored stream byte round-trip and `ctx get --lines` read-back", f"cells of {n_cells}",
        ba["ALL"]["roundtrip"], ha["ALL"]["roundtrip"], pct=False)
    for key, label in (("deterministic_same_state", "Determinism, same state (byte-identical)"),
                       ("deterministic_fresh_state_masked", "Determinism, fresh state (run id masked)")):
        add(label, "1 = holds", int(bn[key]), int(hn[key]), pct=False)
    for key in sorted(bn["extra"]):
        add(f"Check: {key.replace('_', ' ')}", "1 = holds", int(bn["extra"][key]), int(hn["extra"][key]), pct=False)
    add(f"Needle-matrix digest bytes, {n_cells} cells", "bytes",
        ba["ALL"]["digest_bytes_total"], ha["ALL"]["digest_bytes_total"])
    for k in KINDS:
        add(f"Needle-matrix digest bytes, {k} cells ({n_kind})", "bytes",
            ba[k]["digest_bytes_total"], ha[k]["digest_bytes_total"])
    add("Needle-matrix largest single digest", "bytes (cap 16,384)",
        ba["ALL"]["digest_bytes_max"], ha["ALL"]["digest_bytes_max"])
    add("Needle-matrix digest tokens, ctx estimate (bytes//4 per digest)", "tokens",
        ba["ALL"]["digest_tokens_est_total"], ha["ALL"]["digest_tokens_est_total"])
    if tok:
        add("Needle-matrix digest tokens, tiktoken cl100k_base (+-15 run to run)", "tokens",
            tok["base"]["needles"], tok["head"]["needles"])

    bs, hs = base["corpus_summary"], head["corpus_summary"]
    n_items = bs["run"]["total"]["items"]
    for path, label in (("run", "via real `ctx run`"), ("hook", "via real PostToolUse hook")):
        bt, ht = bs[path]["total"], hs[path]["total"]
        b_ex = sum(r[path]["bytes"] for r in base["corpus"] if r["family"] != STRESS)
        h_ex = sum(r[path]["bytes"] for r in head["corpus"] if r["family"] != STRESS)
        add(f"Corpus total digest bytes {label} ({n_items} inputs, {bt['raw_bytes']:,} raw B)", "bytes",
            bt["bytes"], ht["bytes"])
        add(f"Corpus total digest bytes {label}, excluding the stress-error-log inputs", "bytes", b_ex, h_ex)
        add(f"Corpus digest tokens {label}, ctx estimate (bytes//4 per digest)", "tokens",
            bt["tokens_est"], ht["tokens_est"])
        if tok:
            add(f"Corpus digest tokens {label}, tiktoken cl100k_base (+-15 run to run)", "tokens",
                tok["base"][path], tok["head"][path])
            add(f"Corpus digest tokens {label}, tiktoken, excluding stress (+-15 run to run)", "tokens",
                tok["base"][path + "_ex_stress"], tok["head"][path + "_ex_stress"])
    add("Corpus inputs passed through untouched by the hook (under the cap)", "inputs",
        sum(not r["hook"]["rewritten"] for r in base["corpus"]),
        sum(not r["hook"]["rewritten"] for r in head["corpus"]), pct=False)
    for path, label in (("run", "ctx run"), ("hook", "hook")):
        for fam in bs[path]["by_family"]:
            b = bs[path]["by_family"][fam]["bytes"]
            h = hs[path]["by_family"][fam]["bytes"]
            add(f"Per-family digest bytes, {label} path: {fam} ({bs[path]['by_family'][fam]['items']} inputs)",
                "bytes", b, h)

    changed = []
    for rb, rh in zip(base["corpus"], head["corpus"]):
        if rb["name"] != rh["name"]:
            raise RuntimeError(f"arms replayed different corpora: {rb['name']!r} vs {rh['name']!r}")
        for path in ("run", "hook"):
            x = mask(bd["corpus"][str(rb["idx"])][path])
            y = mask(hd["corpus"][str(rb["idx"])][path])
            if x != y:
                changed.append(dict(idx=rb["idx"], path=path, family=rb["family"], name=rb["name"],
                                    raw_bytes=rb["raw_bytes"], base_bytes=len(x.encode()),
                                    head_bytes=len(y.encode())))
    inputs_changed = sorted({c["idx"] for c in changed})
    n_dig = 2 * len(base["corpus"])
    if base2 is not None:
        noise = sum(mask(bd["corpus"][k][p]) != mask(bd2["corpus"][k][p])
                    for k in bd["corpus"] for p in ("run", "hook"))
        noise_txt = f"{noise} of {n_dig} digests differ between two BASE runs (noise floor)"
    else:
        noise_txt = "noise floor not measured"
    rows.append(dict(
        name=f"Inputs whose digest changed (of {len(base['corpus'])}; run id masked)", unit="inputs",
        base=noise_txt, head=f"{len(inputs_changed)} inputs, {len(changed)} digests (corpus idx "
        f"{', '.join(map(str, inputs_changed)) or 'none'})",
        change=f"{len(inputs_changed)}/{len(base['corpus'])} changed; "
               f"{len(base['corpus']) - len(inputs_changed)} byte-identical"))
    bh, bt_, bmap = vis_counts(base["corpus"], bd, skipped)
    hh, ht_, hmap = vis_counts(head["corpus"], hd, skipped)
    rows.append(dict(
        name="Exception-line visibility on the real-traceback corpus items (crude substring check)", unit="items",
        base=f"ctx run {bh['run']}/{bt_}, hook {bh['hook']}/{bt_}",
        head=f"ctx run {hh['run']}/{ht_}, hook {hh['hook']}/{ht_}",
        change="unchanged" if (bh, bt_) == (hh, ht_) else "changed"))
    return rows, changed, {"base": bmap, "head": hmap}


def print_table(rows):
    cols = ("name", "unit", "base", "head", "change")
    cells = [[str(r[c]) for c in cols] for r in rows]
    width = [max(len(cols[i]), *(len(c[i]) for c in cells)) for i in range(len(cols))]
    line = lambda vals: "  ".join(v.ljust(w) for v, w in zip(vals, width)).rstrip()  # noqa: E731
    print(line(cols))
    print(line(["-" * w for w in width]))
    for c in cells:
        print(line(c))


def main():
    ap = argparse.ArgumentParser(description="Release-delta eval: digest quality (deterministic). "
                                 "Runs BASE and HEAD ctx trees in separate subprocesses.")
    ap.add_argument("--base-src", help="BASE tree's src directory (the one containing ctx/)")
    ap.add_argument("--head-src", help="HEAD tree's src directory")
    ap.add_argument("--out-dir", help="directory to write <out-dir>/digest_quality/ into")
    ap.add_argument("--corpus", help="replay this frozen corpus.json instead of building one at run time")
    ap.add_argument("--no-noise-floor", action="store_true", help="skip the second BASE run")
    ap.add_argument("--samples", type=int, default=None, help="ignored: this eval is deterministic")
    ap.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--count-tokens", nargs="+", help=argparse.SUPPRESS)
    ap.add_argument("--src", help=argparse.SUPPRESS)
    ap.add_argument("--raw-out", help=argparse.SUPPRESS)
    ap.add_argument("--work-dir", help=argparse.SUPPRESS)
    ap.add_argument("--git", help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.worker:
        worker(a.src, a.raw_out, a.work_dir, a.corpus, a.git)
        return
    if a.count_tokens:
        count_tokens(a.count_tokens)
        return
    if not (a.base_src and a.head_src and a.out_dir):
        ap.error("--base-src, --head-src and --out-dir are required")
    base_src, head_src = Path(a.base_src).resolve(), Path(a.head_src).resolve()
    for label, p in (("base", base_src), ("head", head_src)):
        if not (p / "ctx" / "__init__.py").is_file():
            raise SystemExit(f"--{label}-src has no ctx package: {p}")
    if base_src == head_src:
        raise SystemExit(f"--base-src and --head-src resolve to the same directory: {base_src}")
    git = shutil.which("git")
    if not git:
        raise SystemExit("git not found on PATH")
    out = Path(a.out_dir).resolve() / NAME
    out.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    tmp = Path(tempfile.mkdtemp(prefix="dq-parent-"))
    load_before = list(os.getloadavg()) if hasattr(os, "getloadavg") else None
    try:
        corpus_file = out / "corpus.json"
        corpus_meta = {"frozen_input": bool(a.corpus)}
        if a.corpus:
            with open(a.corpus, encoding="utf-8") as f:
                items = json.load(f)
        else:
            items, meta = build_corpus(head_src, tmp, token)
            corpus_meta.update(meta)
        if not 1 <= len(items) <= MAX_CORPUS_ITEMS:
            raise SystemExit(f"corpus has {len(items)} items")
        corpus_file.write_text(json.dumps(items, indent=1), encoding="utf-8")
        corpus_sha = hashlib.sha256(corpus_file.read_bytes()).hexdigest()

        base = run_arm("base", base_src, out, corpus_file, git, token)
        head = run_arm("head", head_src, out, corpus_file, git, token)
        base2 = None if a.no_noise_floor else run_arm("base_repeat", base_src, out, corpus_file, git, token)
        if base["ctx_version"] == head["ctx_version"]:
            print(f"warning: both trees report ctx.__version__ == {base['ctx_version']!r}; "
                  "are the two worktrees really different releases?", file=sys.stderr)
        load_after = list(os.getloadavg()) if hasattr(os, "getloadavg") else None

        def load_json(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)

        dig = {arm: load_json(out / f"{arm}.json.digests.json") for arm in ("base", "head")}
        dig2 = load_json(out / "base_repeat.json.digests.json") if base2 is not None else None
        tok = None
        tokenizer = "unavailable"
        files = [str(out / "base.json.digests.json"), str(out / "head.json.digests.json")]
        try:
            o, e, rc = sh([sys.executable, str(Path(__file__).resolve()), "--count-tokens", *files],
                          env=child_env(token, extra={"TMPDIR": str(tmp)}), timeout=SUB_TIMEOUT_S)
            if rc == 0:
                res = json.loads(o.strip().splitlines()[-1])
                tok = {"base": res[files[0]], "head": res[files[1]]}
                tokenizer = "tiktoken cl100k_base (OpenAI BPE; a proxy, not Claude's tokenizer)"
            else:
                tokenizer = "unavailable: " + e.strip().splitlines()[-1][:200] if e.strip() else "unavailable"
        except (subprocess.TimeoutExpired, ValueError, IndexError):
            tokenizer = "unavailable (timed out or unparsable)"

        rows, changed, vis_map = build_rows(base, head, dig["base"], dig["head"], tok, base2, dig2,
                                            corpus_meta.get("pytest_variants_skipped", ()))
        (out / "compare.json").write_text(json.dumps(
            dict(changed_digests=changed, tokens=tok, visibility_check=vis_map,
                 note="digests compared with the run id masked"), indent=1))
        fam_counts, src_counts = {}, {}
        for it in items:
            fam_counts[it["family"]] = fam_counts.get(it["family"], 0) + 1
            src_counts[it["source"].split("(")[0]] = src_counts.get(it["source"].split("(")[0], 0) + 1
        summary = {
            "probe": NAME, "rows": rows,
            "ctx_files": {"base": base["ctx_file_rel"], "head": head["ctx_file_rel"]},
            "ctx_versions": {"base": base["ctx_version"], "head": head["ctx_version"]},
            "environment": environment(str(out), load_before, load_after, git),
            "inputs": {
                "seeds": None,
                "seeds_note": "no randomness: fixed filler, fixed needle seeds (<mult>-<position>-<kind>), fixed corpus",
                "needle_matrix": {"multiples_of_cap": list(MULTS), "positions": list(POSITIONS), "kinds": list(KINDS),
                                  "cap_bytes": base["needles"]["cap_bytes"], "cells": len(base["needles"]["cells"])},
                "corpus": {"items": len(items), "raw_bytes": base["corpus_summary"]["run"]["total"]["raw_bytes"],
                           "sha256": corpus_sha, "file": "corpus.json", "by_family": fam_counts,
                           "by_source": src_counts, **corpus_meta,
                           "provenance": [{"idx": i, "name": r["name"], "family": r["family"], "source": r["source"],
                                           "raw_bytes": r["raw_bytes"]} for i, r in enumerate(base["corpus"])]},
                "tokenizer": tokenizer,
                "noise_floor_run": base2 is not None,
                "ctx_versions": {"base": base["ctx_version"], "head": head["ctx_version"]},
                "head_corpus_source": "<head-src>/../evals/coverage_corpus.py",
            },
        }
        (out / "summary.json").write_text(json.dumps(summary, indent=1))
        print_table(rows)
        print(f"\nctx_files: {summary['ctx_files']}  ctx_versions: {summary['ctx_versions']}"
              f"\nsummary: {out / 'summary.json'}")
    finally:
        kill_leftovers(token)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
