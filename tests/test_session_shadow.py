"""The opt-in session log (``ctx.session_shadow``): off unless the account-home
config says so, what leaves the machine, what is kept, and the truth it is
later scored against. No network: the decision client is replaced."""
from __future__ import annotations

import io
import json
import os
import pwd
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ctx import session_shadow as ss
from ctx.workspace import resolve_workspace

SECRET = "ghp_" + "Q7" * 18


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / ".config" / "ctx").mkdir(parents=True)
    monkeypatch.setattr("ctx.config.account_home", lambda: str(h))
    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("CTX_DECIDER_MODE", raising=False)
    monkeypatch.delenv("CTX_DECIDER_SESSIONS", raising=False)
    return h


def configure(home: Path, body: str) -> None:
    f = home / ".config" / "ctx" / "config.toml"
    f.write_text(body)
    f.chmod(0o600)


ON = '[decider]\nmode = "shadow"\nsessions = "shadow"\n'


@pytest.fixture
def root(tmp_path, home):
    r = tmp_path / "ws"
    (r / "src").mkdir(parents=True)
    for name in ("a.py", "b.py", "c.py"):
        (r / "src" / name).write_text("x = 1\n")
    return r


@pytest.fixture
def sent(monkeypatch):
    """Every request body the client would have sent; the answers are always 0.1 and 0.2."""
    out = []

    def ask(self, text, questions):
        out.append(text)
        assert set(questions) == {"edit", "depends"}
        return {k: {"type": "noul", "p": p, "confidence": 1 - p} for k, p in (("edit", 0.1), ("depends", 0.2))}, 100

    monkeypatch.setattr("ctx.digest.decision_client.DecisionClient.ask", ask)
    monkeypatch.setattr("ctx.digest.decision_client.check_answers", lambda a, s: a)
    return out


class Transcript:
    """Writes the rows Claude Code writes."""

    def __init__(self, path: Path) -> None:
        self.path, self.n = path, 0
        path.write_text("")

    def row(self, **row) -> None:
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    def user(self, text: str) -> None:
        self.row(type="user", message={"role": "user", "content": text}, timestamp="2026-12-27T01:00:00.000Z")

    def agent(self, *parts, tokens: int = 1000, stamp: str = "2026-12-27T01:00:05.000Z", **extra) -> None:
        self.n += 1
        for part in parts:                                   # one row per block, same message id
            self.row(type="assistant", timestamp=stamp, **extra, message={
                "id": f"m{self.n}", "model": "claude-sonnet-5", "content": [part],
                "usage": {"input_tokens": 2, "cache_read_input_tokens": tokens - 2, "cache_creation_input_tokens": 0}})
            self.row(type="user", message={"role": "user", "content": [{"type": "tool_result", "content": "ok"}]})


def text(t):
    return {"type": "text", "text": t}


def tool(name, **args):
    return {"type": "tool_use", "name": name, "input": args}


@pytest.fixture
def talk(tmp_path, root):
    t = Transcript(tmp_path / "t.jsonl")
    t.user("fix the parser")
    t.agent(tool("Read", file_path=str(root / "src/b.py")), tokens=20_000)
    t.agent(tool("Edit", file_path=str(root / "src/a.py"), old_string="x", new_string="FILE-CONTENT"), text("Parser fixed."),
            tokens=90_000)
    return t


def note(t: Transcript, root: Path, prompt: str) -> dict:
    return {"transcript": str(t.path), "at": os.path.getsize(t.path), "ts": ss._seconds("2026-12-27T01:01:05Z"),
            "session": "s1", "cwd": str(root), "prompt": prompt}


# ------------------------------------------------------------ consent
@pytest.mark.parametrize("body", ["", '[decider]\nmode = "on"\n', '[decider]\nsessions = "shadow"\n',
                                  '[decider]\nmode = "on"\nsessions = "yes"\n'])
def test_nothing_is_sent_without_both_switches(home, root, talk, sent, body):
    configure(home, body)
    assert ss.observe(resolve_workspace(cwd=root), note(talk, root, "add a test")) is None
    assert not sent


def test_a_workspace_or_the_environment_can_only_turn_it_off(home, root, talk, sent, monkeypatch):
    configure(home, '[decider]\nmode = "shadow"\n')
    (root / "ctx.toml").write_text('version = 1\n[decider]\nsessions = "shadow"\n')
    monkeypatch.setenv("CTX_DECIDER_SESSIONS", "shadow")
    assert resolve_workspace(cwd=root).config.decider.sessions == "off"
    configure(home, ON)
    assert resolve_workspace(cwd=root).config.decider.sessions == "shadow"
    monkeypatch.setenv("CTX_DECIDER_SESSIONS", "off")
    assert resolve_workspace(cwd=root).config.decider.sessions == "off"
    monkeypatch.delenv("CTX_DECIDER_SESSIONS")
    (root / "ctx.toml").write_text("version = 1\n[decider]\nsessions = false\n")
    assert ss.observe(resolve_workspace(cwd=root), note(talk, root, "add a test")) is None
    assert not sent


# ------------------------------------------------------------ what is sent and kept
def test_sends_names_and_typed_words_only_and_keeps_numbers(home, root, talk, sent):
    configure(home, ON)
    prompt = f"now the lexer, token {SECRET}\n<pasted_content id=\"1\">PASTED LOG</pasted_content id=\"1\">"
    row = ss.observe(resolve_workspace(cwd=root), note(talk, root, prompt))
    (body,) = sent
    assert "fix the parser (Parser fixed.)" in body and "- src/a.py\n- src/b.py" in body and "now the lexer" in body
    assert SECRET not in body and "PASTED LOG" not in body and "FILE-CONTENT" not in body
    assert body.index("now the lexer") > body.index("src/a.py")
    assert (row["p"], row["tokens"], row["start_tokens"], row["idle_s"]) == (0.2, 90_000, 20_000, 60)
    assert row["answers"] == {"edit": 0.1, "depends": 0.2}          # the higher one decides
    assert row["break_even"] == pytest.approx(12.5 * 20 / 70, abs=0.06)      # write/read price ratio 12.5
    (ledger,) = (Path(os.environ["CTX_STATE_HOME"]) / "ledgers").rglob(ss.LEDGER)
    kept = ledger.read_text()
    assert "lexer" not in kept and "a.py" not in kept
    assert not (root / ".ctx-session-reads" / ss.LEDGER).exists()


@pytest.mark.parametrize("limit,where", [(ss.PROMPT_CHARS, "new"), (ss.PROMPT_CHARS // 3, "asked"), (ss.SUMMARY_CHARS, "done")])
def test_a_secret_across_a_cut_is_not_sent_in_half(limit, where):
    for shown in range(1, len(SECRET)):
        long = "a " * ((limit - shown) // 2) + " " * ((limit - shown) % 2) + SECRET + " tail"
        got = ss.evidence([(long if where == "asked" else "x", long if where == "done" else "")], ["f.py"],
                          long if where == "new" else "y")
        assert "Q7Q7" not in got, shown


def test_the_question_is_the_measured_one():
    got = ss.evidence([("one", ""), ("two", "did two"), ("three", ""), ("four", "")], ["src/a.py"], "five")
    assert got == ("A coding agent's session so far.\nRequests, oldest first, and what was done:\n- two (did two)\n- three\n- four\n"
                   "Files touched in this session:\n- src/a.py\n\nThe engineer's new request:\nfive")


@pytest.mark.parametrize("prompt", ["", "<pasted_content id=\"1\">only a paste</pasted_content id=\"1\">",
                                    "<pasted_content id=\"1\"> never closed"])
def test_nothing_typed_nothing_asked(home, root, talk, sent, prompt):
    configure(home, ON)
    assert ss.observe(resolve_workspace(cwd=root), note(talk, root, prompt)) is None
    assert not sent


def test_a_small_session_is_not_asked_about(home, root, tmp_path, sent):
    configure(home, ON)
    t = Transcript(tmp_path / "small.jsonl")
    t.user("fix it")
    t.agent(tool("Edit", file_path=str(root / "src/a.py")), tokens=20_000)
    t.agent(text("done"), tokens=30_000)
    assert ss.observe(resolve_workspace(cwd=root), note(t, root, "next")) is None
    assert not sent


def test_a_failed_request_is_recorded_without_an_answer(home, root, talk, monkeypatch):
    configure(home, ON)
    monkeypatch.setattr("ctx.digest.decision_client.DecisionClient.ask", lambda *a: (_ for _ in ()).throw(TimeoutError()))
    ws = resolve_workspace(cwd=root)
    assert ss.observe(ws, note(talk, root, "next"))["p"] is None
    assert "1 without an answer" in ss.report(ws)


# ------------------------------------------------------------ the truth
@pytest.mark.parametrize("written_first", [False, True])
@pytest.mark.parametrize("name,file,need", [("Edit", "src/a.py", True), ("Edit", "src/c.py", False),
                                            ("Read", "src/b.py", True), ("Bash", "src/a.py", True)])
def test_outcome_comes_from_what_the_agent_did_next(home, root, talk, sent, written_first, name, file, need):
    configure(home, ON)
    if written_first:                       # the host may write the prompt before or after the hook runs
        talk.user("next thing")
        n = note(talk, root, "next thing")
    else:
        n = note(talk, root, "next thing")
        talk.user("next thing")
    ws = resolve_workspace(cwd=root)
    row = ss.observe(ws, n)
    assert row["written"] is written_first
    talk.agent(tool(name, **({"command": f"sed -n 1,9p {file}"} if name == "Bash" else {"file_path": str(root / file)})))
    assert ss.outcome(row, str(root)) is None                      # still running
    late = time.time() + 2 * ss.SETTLED_S
    assert ss.outcome(row, str(root), now=late) == {"need": need, "later": 1}
    talk.user("and another")
    talk.agent(tool("Edit", file_path=str(root / "src/a.py")))     # a later turn is not this prompt's outcome
    assert ss.outcome(row, str(root)) == {"need": need, "later": 2}


def test_reading_an_old_file_to_change_a_new_one_is_not_a_need(root, talk):
    row = note(talk, root, "x")
    talk.user("x")
    talk.agent(tool("Read", file_path=str(root / "src/a.py")))
    talk.agent(tool("Write", file_path=str(root / "src/new.py")))
    assert ss.outcome(row, str(root), now=time.time() + 9999)["need"] is False


def test_rows_nobody_typed_are_not_prompts_and_subagents_do_not_count(root, talk):
    talk.row(type="user", isMeta=True, message={"content": "meta"})
    talk.user("<command-name>/cost</command-name>")
    talk.agent(tool("Read", file_path=str(root / "src/c.py")), isSidechain=True)
    s = ss.read_session(str(talk.path), str(root))
    assert len(s.turns) == 1 and s.files() == ["src/a.py", "src/b.py"] and s.turns[0]["requests"] == 2


def test_compaction_forgets_files_but_not_the_size_of_a_fresh_start(root, talk):
    talk.row(type="system", subtype="compact_boundary")
    s = ss.read_session(str(talk.path), str(root))
    assert s.files() == [] and s.first == 20_000


def test_files_outside_the_workspace_and_secret_files_are_left_out(root):
    (root / ".env").write_text("K=1")
    assert ss._files_of("Read", {"file_path": "/etc/passwd"}, str(root)) == set()
    assert ss._files_of("Bash", {"command": "cat .env src/a.py ../x.py nope.py"}, str(root)) == {"src/a.py"}


def test_break_even_is_zero_on_a_cold_cache_and_none_when_there_is_nothing_to_drop(root, talk):
    s = ss.read_session(str(talk.path), str(root))
    assert ss.break_even(s, idle=299) > 0 and ss.break_even(s, idle=301) == 0.0
    s.hour_cache = True
    assert ss.break_even(s, idle=301) > 0
    s.last = s.first
    assert ss.break_even(s, idle=0) is None


def test_report(home, root, talk, sent, capsys):
    ws = resolve_workspace(cwd=root)
    assert "no session advice recorded" in ss.report(ws)
    configure(home, ON)
    ws = resolve_workspace(cwd=root)
    for file in ("src/c.py", "src/a.py"):
        ss.observe(ws, note(talk, root, "go on " + file))
        talk.user("go on " + file)
        talk.agent(tool("Edit", file_path=str(root / file)), tokens=95_000)
    talk.user("last")
    from ctx.cli import main
    assert main(["--workspace", str(root), "decide", "--session-report"]) == 0
    out = capsys.readouterr().out
    assert "2 prompts recorded, 0 without an answer, 2 with a known outcome" in out
    assert "went back to the session's files in 1 of 2" in out and "ranking (AUC): 0.50" in out
    assert "below p=0.3: 2 times, wrong 1" in out and "too few" in out


# ------------------------------------------------------------ the hook
def fake_pwd(monkeypatch, home):
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(home)))


def test_the_hook_starts_the_log_only_when_configured_and_says_nothing(home, root, talk, monkeypatch):
    from ctx.task_context import run_prompt
    fake_pwd(monkeypatch, home)
    started = []
    monkeypatch.setattr(ss, "spawn", started.append)
    payload = json.dumps({"prompt": "next", "transcript_path": str(talk.path), "session_id": "s", "cwd": str(root)})
    assert run_prompt("claude-code", payload) == "{}\n" and not started        # no config file
    configure(home, '[decider]\nmode = "on"\n')
    assert run_prompt("claude-code", payload) == "{}\n" and not started
    configure(home, ON)
    assert run_prompt("claude-code", payload) == "{}\n" and len(started) == 1
    assert run_prompt("codex", '{"prompt": "no transcript"}') == "{}\n" and len(started) == 1

    def broken(payload):
        raise OSError("no more processes")

    monkeypatch.setattr(ss, "spawn", broken)
    assert run_prompt("claude-code", payload) == "{}\n"


def test_spawn_hands_over_the_note_and_the_child_survives_anything(home, root, talk, monkeypatch, tmp_path):
    seen = {}

    class Pipe(io.BytesIO):
        def close(self):
            seen["note"] = json.loads(self.getvalue())

    def popen(argv, **kw):
        seen["argv"], seen["detached"] = argv, kw["start_new_session"]
        return SimpleNamespace(stdin=Pipe())

    monkeypatch.setattr(subprocess, "Popen", popen)
    ss.spawn({"prompt": "p" * 8001, "transcript_path": str(talk.path)})
    assert not seen                                                 # too long: skipped, never cut
    ss.spawn({"prompt": "p" * 8000, "transcript_path": str(talk.path), "session_id": "s", "cwd": str(root)})
    assert seen["argv"][1:] == ["-P", "-m", "ctx.session_shadow"] and seen["detached"]
    assert seen["note"]["at"] == os.path.getsize(talk.path) and len(seen["note"]["prompt"]) == 8000
    monkeypatch.undo()
    for junk in (b"", b"[]", b"{}", json.dumps({"cwd": str(root)}).encode()):
        done = subprocess.run(seen["argv"], input=junk,
                              capture_output=True, env={**os.environ, "PYTHONPATH": str(Path(ss.__file__).parents[1]),
                                                        "CTX_STATE_HOME": str(tmp_path / "state")})
        assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
