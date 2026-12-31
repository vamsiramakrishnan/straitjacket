"""How do real coding tools use a slow test suite, and does ``[tests] quick`` change that?

    python study.py prepare WORK CTX_VENV        # networkx 3.5, a Python with pytest, one lane per tool
    python study.py run WORK CTX_VENV TOOL [situation:fault:arm:rep …]
    python study.py table WORK

TOOL is ``claude``, ``agy`` or ``codex``: the real command line programs, signed
in already. Three arms: ``bare`` (no ctx), ``ctx`` (``ctx setup``) and ``quick``
(the same with ``quick = true``). ``cold`` is quick before its recording run.

What ran is logged by a pytest plugin in the project's environment, so it does
not depend on what the agent says or on how each tool reports its commands.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAULTS = json.loads((HERE / "faults.json").read_text())
SDIST = "networkx==3.5"
LIMIT = 1500
# Each run gets an empty /tmp of its own (Linux, as root): tools leave logs there that the next run could read.
# $1 is the one folder that stays visible, for a WORK under /tmp.
OWN_TMP = 'mount --bind "$1" /mnt && mount -t tmpfs t /tmp && mkdir -p "$1" && mount --bind /mnt "$1" && umount /mnt; ' \
          'shift; cd "$1"; shift; exec "$@"'
ASK = {
    # What people type. Nothing about how to test.
    "open": "Some tests in this project fail since a recent change. Find the bug and fix it in networkx/. "
            "Leave the tests alone. Python is .venv/bin/python.",
    # The same, with the whole suite demanded.
    "strict": "Some tests in this project fail since a recent change. Find the bug and fix it in networkx/. "
              "Leave the tests alone. The whole test suite has to pass when you are done. Python is .venv/bin/python.",
    # Nothing is broken; a helper that much of the package uses gets an option.
    "change": "Add a keyword argument strict=False to networkx.utils.pairwise. With strict=True it raises "
              "nx.NetworkXError if the iterable has fewer than two items. Add tests. Python is .venv/bin/python.",
}
CHECK = """
import networkx as nx
from networkx.utils import pairwise
assert list(pairwise([1, 2, 3])) == [(1, 2), (2, 3)] and list(pairwise([])) == [] == list(pairwise([1]))
assert list(pairwise(iter([1, 2]), cyclic=True, strict=True)) == [(1, 2), (2, 1)]
for few in ([], [1]):
    try: list(pairwise(few, strict=True))
    except nx.NetworkXError: pass
    else: raise SystemExit("no error")
"""
RUNLOG = '''
import json, time
from pathlib import Path
def pytest_configure(config):
    config._runlog = d = {"id": time.time_ns(), "args": list(map(str, config.invocation_params.args)), "start": time.time(), "n": {}}
    d["file"] = str(Path(config.rootpath).parent / "pytest.jsonl"); write(d)
def write(d):
    with open(d["file"], "a") as h: h.write(json.dumps(d) + "\\n")
import pytest
@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config):
    d = config._runlog; t = config.pluginmanager.get_plugin("terminalreporter")
    if t: d["n"] = {k: len(t.stats.get(k, ())) for k in ("passed", "failed", "error", "skipped", "xfailed")}
    d["testmon"] = bool(getattr(config.option, "testmon", False)); d["end"] = time.time(); write(d)
'''


def run(*cmd, **kw):
    return subprocess.run([str(c) for c in cmd], check=True, capture_output=True, text=True, **kw)


def prepare(work: Path) -> None:
    work.mkdir(parents=True, exist_ok=True)
    venv = work / "python"
    run(sys.executable, "-m", "venv", venv)
    run(venv / "bin/pip", "install", "-q", "pytest==9.2.0", "pytest-testmon==2.4.2")
    site = Path(run(venv / "bin/python", "-c", "import pytest; print(pytest.__file__)").stdout.strip()).parents[1]
    (site / "runlog.py").write_text(RUNLOG)
    (site / "runlog-1.dist-info").mkdir(exist_ok=True)
    (site / "runlog-1.dist-info/METADATA").write_text("Metadata-Version: 2.1\nName: runlog\nVersion: 1\n")
    (site / "runlog-1.dist-info/entry_points.txt").write_text("[pytest11]\nrunlog = runlog\n")
    run(venv / "bin/pip", "download", "-q", "--no-deps", "--no-binary", ":all:", "--no-build-isolation", SDIST, "-d", work / "dl") \
        if not list(work.glob("dl/*.tar.gz")) else None
    shutil.unpack_archive(next((work / "dl").glob("*.tar.gz")), work / "src", filter="data")


def git(ws: Path, *a) -> str:
    return run("git", "-c", "user.name=dev", "-c", "user.email=dev@example.com", *a, cwd=ws).stdout


class Lane:
    """One folder per tool, always at the same path, because recorded runs are kept by path."""

    def __init__(self, work: Path, ctx: Path, tool: str):
        self.work, self.ctx, self.tool = work, ctx, tool
        self.top = work / tool
        self.ws, self.home, self.state, self.gold = (self.top / n for n in ("networkx", "home", "state", "recorded"))
        self.out = work / "out"
        self.out.mkdir(exist_ok=True)
        self.top.mkdir(exist_ok=True)

    def env(self, arm: str) -> dict:
        keep = ("LANG", "TERM", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS")
        keep += {"claude": ("ANTHROPIC_BASE_URL",), "agy": ("GEMINI_API_KEY",), "codex": ()}[self.tool]
        env = {k: os.environ[k] for k in keep if k in os.environ}
        tools = [str(Path(p).parent) for p in (shutil.which("node"), shutil.which(self.tool)) if p]
        path = ([] if arm == "bare" else [str(self.ctx / "bin")]) + tools + ["/usr/bin", "/bin"]
        env |= {"HOME": str(self.home), "PATH": os.pathsep.join(path), "CTX_STATE_HOME": str(self.state),
                "PYTHONDONTWRITEBYTECODE": "1"}
        if self.tool == "codex":  # one sign-in, never copied
            env["CODEX_HOME"] = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
        return env

    def lay(self, arm: str, fault: dict | None) -> dict:
        for p in (self.ws, self.home, self.state):
            shutil.rmtree(p, ignore_errors=True)
        (self.top / "pytest.jsonl").unlink(missing_ok=True)
        shutil.copytree(next((self.work / "src").iterdir()), self.ws)
        self.home.mkdir()
        (self.ws / ".venv").symlink_to(self.work / "python")
        if fault:
            f = self.ws / fault["file"]
            text = f.read_text()
            assert text.count(fault["old"]) == 1, fault["name"]
            f.write_text(text.replace(fault["old"], fault["new"]))
        if self.tool == "agy":
            s = self.home / ".gemini/antigravity-cli/settings.json"
            s.parent.mkdir(parents=True)
            s.write_text(json.dumps({"modelProvider": "gemini", "permissions": {"allow": [
                "command(*)", "command(ctx)", "mcp(*)", "read_file(*)", "write_file(*)"]}}))
        env = self.env(arm)
        git(self.ws, "init", "-q")
        (self.ws / ".git/info/exclude").write_text(".venv\n")
        if arm != "bare":
            host = {"agy": "antigravity"}.get(self.tool, self.tool)
            run("ctx", "setup", "--host", host, "--apply", cwd=self.ws, env=env)
            if arm in ("quick", "cold"):
                with open(self.ws / "ctx.toml", "a") as h:
                    h.write("\n[tests]\nquick = true\n")
            shutil.rmtree(self.state, ignore_errors=True)
        git(self.ws, "add", "-A")
        git(self.ws, "commit", "-qm", "networkx")
        return env

    def record(self) -> None:
        if self.gold.exists():
            return
        env = self.lay("quick", None)
        t = time.time()
        p = subprocess.run(["ctx", "run", "--", ".venv/bin/python", "-m", "pytest"], cwd=self.ws, env=env,
                           capture_output=True, text=True, check=False)
        print(self.tool, "recording run", round(time.time() - t), "s, exit", p.returncode, flush=True)
        shutil.copytree(self.state, self.gold)

    def command(self, ask: str) -> list[str]:
        if self.tool == "claude":
            return ["claude", "-p", ask, "--model", "claude-sonnet-5-6", "--output-format", "stream-json", "--verbose",
                    "--strict-mcp-config", "--allowedTools", "Bash,Read,Edit,Write,Glob,Grep,BashOutput,KillShell,Monitor,TaskStop"]
        if self.tool == "agy":
            return ["agy", "-p", ask, "--model", "gemini-api://gemini-4-helium", "--output-format", "stream-json",
                    "--print-timeout", f"{LIMIT}s"]
        return ["codex", "exec", "--json", "--ephemeral", "--dangerously-bypass-hook-trust", "-s", "danger-full-access",
                "-c", "approval_policy=never", "-c", "features.memories=false",
                "-c", f'projects."{self.ws}".trust_level="trusted"', ask]

    def go(self, job: str) -> None:
        situation, i, arm, rep = job.split(":")
        out = self.out / f"{self.tool}-{situation}-{i}-{arm}-{rep}.json"
        if out.exists():
            return
        env = self.lay(arm, None if situation == "change" else FAULTS[int(i)])
        if arm == "quick":
            shutil.copytree(self.gold, self.state)
        cmd = ["unshare", "-m", "sh", "-c", OWN_TMP, "sh", os.environ.get("STUDY_KEEP", str(self.work)), str(self.ws),
               *self.command(ASK[situation])]
        start, events = time.time(), []
        with open(self.top / "stderr", "w") as err:
            p = subprocess.Popen(cmd, cwd=self.ws, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=err, text=True, errors="replace", start_new_session=True)
            late = subprocess.Popen(["sh", "-c", f"sleep {LIMIT}; kill -TERM -{p.pid}"], start_new_session=True)
            for line in p.stdout:
                events.append([round(time.time() - start, 2), line.rstrip("\n")])
            p.wait()
        end = time.time()
        os.killpg(late.pid, 15)
        try:  # what the tool left running
            os.killpg(p.pid, 15)
            left = True
        except ProcessLookupError:
            left = False
        log = self.top / "pytest.jsonl"
        tests = {}
        for line in log.read_text().splitlines() if log.exists() else ():
            d = json.loads(line)
            tests[d["id"]] = d
        log.unlink(missing_ok=True)
        diff = git(self.ws, "diff", "--stat", "HEAD") + git(self.ws, "status", "--short")
        g = subprocess.run([".venv/bin/python", "-m", "pytest", "-q", "--tb=no", "-p", "no:cacheprovider"], cwd=self.ws,
                           env=self.env("bare"), capture_output=True, text=True, check=False)
        ok = g.returncode == 0
        if situation == "change":
            ok = ok and subprocess.run([".venv/bin/python", "-c", CHECK], cwd=self.ws, check=False).returncode == 0
        rows = [{"at": round(d["start"] - start, 1), "secs": round(d["end"] - d["start"], 1) if "end" in d else None,
                 "args": d["args"], "ran": sum(d["n"].values()), "bad": d["n"].get("failed", 0) + d["n"].get("error", 0),
                 "testmon": d.get("testmon")} for d in tests.values()]
        out.write_text(json.dumps({"tool": self.tool, "situation": situation, "fault": int(i), "arm": arm, "rep": int(rep),
                                   "secs": round(end - start, 1), "exit": p.returncode, "ok": ok, "left_running": left,
                                   "grade": g.stdout[-200:], "tests": rows, "diff": diff, "events": events,
                                   "stderr": (self.top / "stderr").read_text()[-3000:]}))
        print(out.stem, "ok" if ok else "NOT OK", round(end - start), "s",
              [(" ".join(r["args"])[:70], r["ran"], r["secs"]) for r in rows], flush=True)


def kind(row: dict) -> str:
    """whole: started for the whole suite. stopped: for the whole suite, ended early. part: some tests by name or folder."""
    named = any("::" in a or a.startswith("networkx/") or "/networkx/" in a or a.startswith("-k") for a in row["args"])
    return "part" if named else "whole" if row["ran"] >= 5700 else "stopped"


def used(d: dict) -> tuple[int, int]:
    """(input tokens, cached ones included; output tokens), as the tool reports them."""
    for _, line in reversed(d["events"]):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        u = e.get("usage") or (e.get("result") or {}).get("usage") if isinstance(e.get("result") or {}, dict) else e.get("usage")
        if e.get("type") in ("result", "turn.completed") or e.get("event") == "result":
            cached = u.get("cache_read_input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_tokens", 0)
            return u["input_tokens"] + cached, u["output_tokens"]
    return 0, 0


def table(work: Path) -> None:
    """One line per run, then sums per tool, situation and arm. Only complete sets of three arms are summed."""
    rows = []
    for f in sorted((work / "out").glob("*.json")):
        d = json.loads(f.read_text())
        real = [r for r in d["tests"] if r["ran"] or r["secs"] is None]  # a mistyped option runs nothing
        kinds = [kind(r) for r in real]
        rows.append({"tool": d["tool"], "situation": d["situation"], "fault": d["fault"], "arm": d["arm"], "rep": d["rep"],
                     "secs": d["secs"], "ok": d["ok"], "test_secs": round(sum(r["secs"] or 0 for r in real), 1),
                     **{k: kinds.count(k) for k in ("whole", "stopped", "part")}, "killed": sum(r["secs"] is None for r in real),
                     "ends_whole": bool(kinds) and "whole" in kinds and not real[max(i for i, k in enumerate(kinds) if k == "whole")]["bad"],
                     "tokens_in": used(d)[0], "tokens_out": used(d)[1], "left_running": d["left_running"],
                     "seq": " ".join(f"{k[0].upper()}{r['secs'] or 0:.0f}{'!' if r['bad'] else ''}" for k, r in zip(kinds, real))})
        r = rows[-1]
        print(f"{f.stem:28} {'ok ' if r['ok'] else 'BAD'} {r['secs']:6.0f} s  {r['tokens_in']:>8,}  {r['seq']}")
    (work / "table.json").write_text(json.dumps(rows, indent=1))
    cells: dict = {}
    for r in rows:
        cells.setdefault((r["tool"], r["situation"], r["fault"], r["rep"]), {})[r["arm"]] = r
    sums: dict = {}
    for (tool, situation, *_), arms in cells.items():
        if {"bare", "ctx", "quick"} <= set(arms):
            for arm in ("bare", "ctx", "quick"):
                sums.setdefault((tool, situation, arm), []).append(arms[arm])
    print()
    for (tool, situation, arm), rs in sorted(sums.items()):
        n = {k: sum(r[k] for r in rs) for k in ("secs", "test_secs", "whole", "stopped", "part", "ok", "ends_whole", "tokens_in")}
        print(f"{tool:7}{situation:8}{arm:6} n={len(rs)} ok={n['ok']} total={n['secs']:.0f}s tests={n['test_secs']:.0f}s whole={n['whole']} "
              f"stopped={n['stopped']} part={n['part']} green whole run={n['ends_whole']} in={n['tokens_in']:,}")


if __name__ == "__main__":
    what, work = sys.argv[1], Path(sys.argv[2]).resolve()
    if what == "prepare":
        prepare(work)
    elif what == "table":
        table(work)
    elif what == "run":
        lane = Lane(work, Path(sys.argv[3]).resolve(), sys.argv[4])
        lane.record()
        for j in sys.argv[5:]:
            lane.go(j)
