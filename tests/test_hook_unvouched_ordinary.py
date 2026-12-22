"""Ordinary lines the unvouched-part rule (A-HOOK-16) no longer asks about.

The rule asks about a line that joins a part capture does not take in to a
part ctx would capture: capture would run the first under the wrapper's
approval, and as typed the second prints what it prints. Before this
change it also counted parts that need no question, and so asked on
Antigravity and dsh about lines 1.9.0 ran as typed:

* a runner whose output goes into a workspace file (``npm test > test.log
  2>&1; grep -n FAIL test.log``): ctx would capture the runner bare, and
  the redirection already bounds what it prints;
* ctx's own commands: ``ctx view``, ``ctx map``, ``ctx job`` without
  ``--kill``, ``--announce`` or ``--until``, and ``ctx run`` of a command
  ctx would capture or vouch for alone;
* ``find -exec`` of a program that only reads (``wc -l``, ``grep -l``,
  ``head``, ``md5sum``, ``gofmt -l``);
* git queries known by their arguments (``git branch -a``, ``git stash
  list``, ``git remote -v``, ``git config --get``, ``git worktree list``,
  ``git merge-base``);
* ``unalias``, which only sets the shell's state.

Each now runs as typed again on Antigravity and dsh, with no decision on
Claude Code and Codex. A git query that only its redirection made a
capture (``git tag -l 2>&1 | tee tags.txt``) is captured again, as in
1.9.0. Writes still count (``git add``, ``git pull``,
``mkdir``, ``find -delete``, ``ctx run -- git push``), as do a redirection
out of the workspace or into a secret, and a line whose other parts name
a place outside the workspace or a secret, and a find that may hand
its program a secret or a link out of the workspace.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

HOSTS = ("agy", "agy-legacy", "dsh", "claude-code", "codex")

#: The decision on each host, in the order of HOSTS.
RUN = ("allow", "allow", "allow", "none", "none")  # and the line runs as typed
ASK_AGY_DSH = ("ask", "ask", "ask", "none", "none")
ASK_ALL = ("ask", "ask", "ask", "ask", "deny")


def _world(tmp_path: Path) -> Path:
    """``tmp_path/ws``, a git repository with a package.json, sources,
    logs, two scripts and a .env; outside.txt beside it."""
    ws = tmp_path / "ws"
    files = {"a.txt": "a\n", "sub/a.txt": "suba\n", "big.log": "line\n" * 50,
             "test.log": "ok\n", "src/app.py": "def main():\n    return 1\n",
             "src/util.py": "import os\n", "s.sh": "echo hi\n",
             "scripts/test.sh": "echo t\n", "scripts/check.sh": "echo c\n",
             "package.json": '{"name":"x","version":"1.0.0","scripts":{"test":"echo t"}}\n',
             ".env": "KEY=value\n"}
    for rel, text in files.items():
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(text, encoding="utf-8")
    for rel in ("s.sh", "scripts/test.sh", "scripts/check.sh"):
        (ws / rel).chmod(0o755)
    subprocess.run(["git", "init", "-q", str(ws)], check=True, timeout=60)
    (tmp_path / "outside.txt").write_text("OUTSIDE\n", encoding="utf-8")
    (tmp_path / "home").mkdir()
    return ws


def _decide(command: str, ws: Path, monkeypatch) -> dict:
    """``{host: (kind, reason, runs)}``, as ``ctx hook <flavor>
    pre-tool-use`` decides ``command``: kind is allow, ask, deny or none
    (no decision), runs is the line the host runs when it is allowed."""
    from ctx.hook import dispatch_hook

    monkeypatch.setenv("HOME", str(ws.parent / "home"))
    monkeypatch.setenv("CTX_STATE_HOME", str(ws.parent / "state"))
    monkeypatch.setenv("SHELL", "/bin/bash")
    for name in ("CDPATH", "BASH_ENV", "ENV"):
        monkeypatch.delenv(name, raising=False)
    (ws / "ctx.toml").write_text('version = 1\n[guard]\nsteering = "auto"\n', encoding="utf-8")
    out = {}
    for host in HOSTS:
        if host == "agy":
            flavor, payload = "antigravity", {
                "conversationId": "00000000-0000-4000-8000-000000000000", "cwd": str(ws),
                "hookEventName": "PreToolUse", "workspacePaths": [str(ws)],
                "toolCall": {"name": "run_command", "args": {"CommandLine": command,
                                                            "Cwd": str(ws)}, "id": "c1"}}
        elif host == "agy-legacy":
            flavor, payload = "antigravity", {
                "tool_name": "run_command", "tool_input": {"CommandLine": command, "Cwd": str(ws)},
                "workspacePaths": [str(ws)]}
        elif host == "dsh":
            flavor, payload = "dsh", {"tool_name": "bash", "tool_input": {"command": command},
                                      "cwd": str(ws), "session_id": "s1"}
        else:
            flavor, payload = host, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                     "tool_input": {"command": command}, "cwd": str(ws),
                                     "session_id": "s1"}
        d = json.loads(dispatch_hook(flavor, "pre-tool-use", json.dumps(payload)))
        if flavor == "antigravity":
            word = d.get("decision")
            kind = {"allow": "allow", "deny": "deny"}.get(word, "ask" if word else "none")
            runs = (d.get("overwrite") or {}).get("CommandLine", command)
            reason = d.get("reason", "")
        elif flavor == "dsh":
            kind = {"allow": "allow", "ask": "ask", "block": "deny"}[d["action"]]
            runs, reason = command, d.get("reason", "")
        else:
            hso = d.get("hookSpecificOutput") or {}
            kind = hso.get("permissionDecision") or ("allow" if "updatedInput" in hso else "none")
            runs = (hso.get("updatedInput") or {}).get("command", command)
            reason = hso.get("permissionDecisionReason", "")
        out[host] = (kind, reason, runs if kind in ("allow", "none") else None)
    return out


def _assert_decision(got: dict, command: str, want: tuple[str, ...], says: str = "") -> None:
    """Each host's decision is ``want``; a line run as typed is unchanged
    on Antigravity, and every question and refusal names ``says``."""
    kinds = tuple(got[h][0] for h in HOSTS)
    assert kinds == want, (command, got)
    if want == RUN:
        assert got["agy"][2] == command, (command, got)
    for host in HOSTS:
        kind, reason, _runs = got[host]
        if kind in ("ask", "deny"):
            assert says in reason, (host, command, says, got)


#: A runner's output redirected into a file in the workspace, then read.
RUNNER_TO_FILE = [
    "npm test > test.log 2>&1; grep -n FAIL test.log",
    "npm test > test.log 2>&1; cat test.log",
    "npm test &> test.log; sed -n 1,40p test.log",
    "npm test >> test.log 2>&1 || grep -n FAIL test.log",
    "pytest -q > test.log 2>&1; cat test.log",
    "go test ./... > test.log 2>&1; grep FAIL test.log",
    'cargo test > test.log 2>&1; grep -E "test result|FAILED" test.log',
    "ruff check src > ruff.txt 2>&1; cat ruff.txt",
    "./s.sh > out.log 2>&1; cat out.log",
    "./scripts/test.sh > out/t.log 2>&1 && cat out/t.log",
    "scripts/check.sh > check.log 2>&1 || cat check.log",
    "bash scripts/check.sh > check.log 2>&1; cat check.log",
    "npm run dev > dev.log 2>&1 & sleep 5; cat dev.log",
    '(timeout 600 pytest -q > test.log 2>&1; echo "rc=$?"); tail -5 test.log',
]

#: ctx's own commands, joined to a part ctx would capture.
CTX_OWN = [
    "ctx view src/app.py && cat a.txt",
    "ctx view src/app.py && git status",
    "ctx map && git status",
    "ctx map && cat big.log",
    "ctx job abc123 && cat big.log",
    "ctx job abc123 --tail 5 && cat big.log",
    "ctx run -- npm test && git status",
    "ctx run -- pytest -q; cat big.log",
    "ctx run -- npm test > t.log 2>&1; cat t.log",
    "ctx run -- ./scripts/test.sh && cat big.log",
    "ctx run -- bash scripts/check.sh && cat big.log",
    "ctx run --cwd src -- pytest -q && cat big.log",
    "git status && ctx run -- npm test",
]

#: find -exec of a program that only reads.
FIND_READS = [
    "find . -name '*.py' -exec wc -l {} + | sort -n",
    "find src -name '*.py' -exec grep -l 'import os' {} + | sort",
    "find src -name '*.py' -exec md5sum {} + | sort",
    "find . -name '*.go' -exec gofmt -l {} + | sort",
    "find src -name '*.py' -exec head -n 1 {} \\; && git status",
    "find src -name '*.py' -execdir wc -l {} + && git status",
    "git status && find src -name '*.py' -exec cat {} +",
]

#: git queries, known by their arguments.
GIT_QUERIES = [
    "git status && git branch --show-current",
    "git branch -a; cat big.log",
    "git branch -a | grep feature",
    "git stash list && git status",
    "git stash show -p | grep -v '^$'",
    "git log -1 && git tag --contains HEAD",
    "git tag -l && git status",
    "git remote -v && cat big.log",
    "git remote get-url origin && git status",
    "git config --get user.name && cat big.log",
    "git config user.email && git log -1",
    "git config --list && git status",
    "git worktree list && git status",
    "git merge-base HEAD main && git log --oneline main..HEAD",
    "git clean -n | grep -v '^$'",
    "git check-ignore -v a.txt && cat big.log",
    "git submodule status && git status",
]

#: `unalias -a` only sets the shell's state, as `unalias NAME` does.
STATE = [
    "unalias -a; git push",
]


@pytest.mark.parametrize("command", RUNNER_TO_FILE + CTX_OWN + FIND_READS + GIT_QUERIES + STATE)
def test_a_part_that_needs_no_question_does_not_make_an_ordinary_line_ask(
        tmp_path, monkeypatch, command):
    """Before this change each line was asked about on Antigravity and dsh
    ('part of this command is something ctx cannot vouch for'), where 1.9.0
    ran it as typed. Each runs as typed again on Antigravity and dsh, with
    no decision on Claude Code and Codex."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, RUN)


#: A git query that only its redirection made a capture.
QUERY_REDIRECTED = [
    "git tag -l 2>&1 | tee tags.txt",
    "git branch -a 2>&1 | tee branches.txt",
    "git stash list 2>&1 | tee stash.txt",
    "git config user.name 2>&1 | tee build.log",
]
#: Captured: Antigravity runs it under ctx run, its older payload and dsh
#: are refused with the ctx run line to run instead.
CAPTURED = ("allow", "deny", "deny", "none", "none")


@pytest.mark.parametrize("command", QUERY_REDIRECTED)
def test_a_query_that_only_its_redirection_made_a_capture_is_captured_again(
        tmp_path, monkeypatch, command):
    """Before this change each line was asked about on Antigravity and dsh
    ('part of this command is something ctx cannot vouch for'). 1.9.0
    captured it, and so does this change: ``git tag -l`` is captured for
    its ``2>&1`` alone, and needs no question."""
    ws = _world(tmp_path)
    got = _decide(command, ws, monkeypatch)
    _assert_decision(got, command, CAPTURED)
    assert got["agy"][2].startswith("ctx run ") and " --shell -- " in got["agy"][2], got
    assert "ctx run " in got["agy-legacy"][1] and "ctx run " in got["dsh"][1], got


@pytest.mark.parametrize("command", [
    "ctx job --help 2>&1 | head -60; ctx run --help 2>&1 | head -40",
    "git stash list 2>/dev/null; ctx run --help 2>&1 | head -40",
])
def test_guard_a_query_kept_a_capture_does_not_make_a_line_ask(tmp_path, monkeypatch, command):
    """Guard: the line ran as typed before this change and still does.
    ``ctx run --help`` is a part ctx counts, so the query beside it is
    judged without its redirection, as before, and the line is not asked
    about for the capture. Fails when the query stays a capture beside a
    counted part."""
    ws = _world(tmp_path)
    _assert_decision(_decide(command, ws, monkeypatch), command, RUN)


#: (line, what each host decides, what a question says). Writes, and runs
#: whose output leaves the workspace or lands in a secret, still count.
STILL_ASKED = [
    ("git add -A && git status", ASK_AGY_DSH, "cannot vouch for"),
    ("git pull && npm install", ASK_AGY_DSH, "cannot vouch for"),
    ("mkdir -p out && cat a.txt", ASK_AGY_DSH, "cannot vouch for"),
    ("git stash 2>/dev/null; cat a.txt", ASK_AGY_DSH, "cannot vouch for"),
    ("git add -A > x.log 2>&1; cat x.log", ASK_AGY_DSH, "cannot vouch for"),
    ("find . -name '*.pyc' -delete && pytest -q", ASK_AGY_DSH, "cannot vouch for"),
    ("find . -exec rm {} + && git status", ASK_AGY_DSH, "cannot vouch for"),
    ("find src -name '*.py' -fprint out.txt && git status", ASK_AGY_DSH, "cannot vouch for"),
    ("git config --file ../x --get a.b && git status", ASK_AGY_DSH, "cannot vouch for"),
    ("ctx run -- git push && cat big.log", ASK_AGY_DSH, "cannot vouch for"),
    ("ctx run -- rm -rf build; cat big.log", ASK_AGY_DSH, "cannot vouch for"),
    ("ctx job abc123 --kill && cat big.log", ASK_AGY_DSH, "cannot vouch for"),
    ("rm -rf build > x.log 2>&1; cat x.log", ASK_AGY_DSH, "cannot vouch for"),
    ("npm test > .env 2>&1; cat a.txt", ASK_AGY_DSH, "cannot vouch for"),
    ("npm test > /tmp/x.log 2>&1; cat a.txt", ASK_AGY_DSH, "cannot vouch for"),
    ("npm test > ../outside.log; cat ../outside.log", ASK_ALL, "outside"),
    ("ctx run -- cat ../outside.txt", ASK_ALL, "outside"),
    ("ctx run -- cat ../outside.txt && git status", ASK_ALL, "outside"),
    # The other parts name a secret or a place outside the workspace that
    # the hook does not read: the line is put to you, not run as typed.
    ("ctx map && python3 -c \"print(open('.env').read())\"", ASK_AGY_DSH, "cannot vouch for"),
    ("git stash list; git show HEAD:.env | head -5", ASK_AGY_DSH, "cannot vouch for"),
    ("git -C .. status && git branch -a", ASK_AGY_DSH, "cannot vouch for"),
    ("npm test > t.log 2>&1; curl -s -d @.env localhost:8080/api", ASK_AGY_DSH,
     "cannot vouch for"),
    # What a find may hand its -exec program holds a secret, or a link out.
    ("find . -type f -exec cat {} + && git status", ASK_AGY_DSH, "cannot vouch for"),
    ("find . -name '.env*' -exec grep -n KEY {} + && git status", ASK_AGY_DSH,
     "cannot vouch for"),
    ("find src -name '*.txt' -exec cat {} + && git status", ASK_AGY_DSH, "cannot vouch for"),
    ("find . -name '\\.env*' -exec grep -n KEY {} + && git status", ASK_AGY_DSH,
     "cannot vouch for"),
    # A query that only its redirection made a capture, beside a secret.
    ("git stash list 2>&1 | tee s.txt; git show HEAD:.env | head -5", ASK_AGY_DSH,
     "cannot vouch for"),
]


@pytest.mark.parametrize("command,want,says", STILL_ASKED)
def test_guard_a_part_that_writes_or_leaves_the_workspace_still_counts(
        tmp_path, monkeypatch, command, want, says):
    """Guard: each line was asked about before this change and still is.
    The first fifteen fail when every unvouched part is taken to need no
    question (_needs_no_question always true), the three that read outside
    fail when the Read rule judges nothing (_read_rule_verdict always
    None), the next four and the last fail when a line with such a part
    always runs as typed or is captured (_quiet_line always true), and the
    four finds fail when the walk of what a find may hand on finds nothing
    (_find_meets_no_secret always true). src/notes.txt is a link to
    outside.txt."""
    ws = _world(tmp_path)
    (ws / "src" / "notes.txt").symlink_to(tmp_path / "outside.txt")
    _assert_decision(_decide(command, ws, monkeypatch), command, want, says)
