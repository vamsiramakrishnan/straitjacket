"""What was said crosses ``/clear`` (``ctx.carry``) and nothing else does."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys

import pytest

from ctx import carry
from ctx.hook import _run_session_start
from ctx.sessiondir import session_reads_dir

SECRET = "ghp_" + "Q7" * 18


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("CTX_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("CTX_SESSION_CARRY", raising=False)
    root = tmp_path / "ws"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "ctx.toml").write_text('[surface]\ngate = "off"\n')
    return root


def user(text, **extra):
    return {"type": "user", "message": {"role": "user", "content": text}, **extra}


def agent(*parts):
    return {"type": "assistant", "message": {"role": "assistant", "content": list(parts)}}


def text(t):
    return {"type": "text", "text": t}


def transcript(tmp_path, *rows):
    f = tmp_path / "old.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return f


TALK = (
    user("use semicolons as the delimiter"),
    agent(text("Looking first."), {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/x/a.py"}}),
    user([{"type": "tool_result", "tool_use_id": "t1", "content": "FILE BODY"}]),
    agent(text("Done: semicolons.")),
)


def end(ws, path, reason="clear"):
    return carry.run_leave(json.dumps({"hook_event_name": "SessionEnd", "reason": reason, "cwd": str(ws),
                                       "transcript_path": str(path), "session_id": "old"}))


def start(ws, source="clear", flavor="claude-code"):
    out = json.loads(_run_session_start(flavor, json.dumps(
        {"hook_event_name": "SessionStart", "source": source, "cwd": str(ws), "session_id": "new"})))
    return out.get("hookSpecificOutput", {}).get("additionalContext", ""), out.get("systemMessage", "")


def test_the_new_session_gets_requests_and_closing_replies_only(ws, tmp_path):
    assert end(ws, transcript(tmp_path, *TALK)) == "{}\n"
    context, shown = start(ws)
    assert context.endswith("USER: use semicolons as the delimiter\nAGENT: Done: semicolons.")
    assert "FILE BODY" not in context and "Looking first" not in context and "a.py" not in context
    assert "1 request," in shown and "/clear again" in shown


def test_a_second_clear_starts_empty(ws, tmp_path):
    end(ws, transcript(tmp_path, *TALK))
    assert start(ws)[0]
    assert start(ws) == ("", "")                                 # the note is used once
    end(ws, transcript(tmp_path, {"type": "system"}))            # nothing was asked in between
    assert start(ws) == ("", "")


@pytest.mark.parametrize("reason,source,flavor", [
    ("logout", "clear", "claude-code"), ("clear", "startup", "claude-code"),
    ("clear", "compact", "claude-code"), ("clear", "clear", "codex")])
def test_only_clear_on_claude_code_carries(ws, tmp_path, reason, source, flavor):
    end(ws, transcript(tmp_path, *TALK), reason)
    assert start(ws, source, flavor) == ("", "")


@pytest.mark.parametrize("how", ["config", "typo", "env"])
def test_it_can_be_turned_off(ws, tmp_path, monkeypatch, how):
    if how == "env":
        monkeypatch.setenv("CTX_SESSION_CARRY", "off")
    else:
        (ws / "ctx.toml").write_text('[surface]\ngate = "off"\n[session]\ncarry = "%s"\n' % ("off" if how == "config" else "onn"))
    end(ws, transcript(tmp_path, *TALK))
    assert not os.path.exists(session_reads_dir(str(ws), carry.NOTE))
    assert start(ws) == ("", "")


def test_a_stale_or_broken_note_carries_nothing(ws, tmp_path):
    end(ws, transcript(tmp_path, *TALK))
    note = session_reads_dir(str(ws), carry.NOTE)
    old = json.load(open(note))
    for body in (json.dumps({**old, "ts": old["ts"] - 3600}), "{", "[]", json.dumps({**old, "transcript": "/gone"}),
                 json.dumps({**old, "ts": "x"})):
        with open(note, "w") as fh:
            fh.write(body)
        assert start(ws) == ("", "")
        assert not os.path.exists(note)


@pytest.mark.parametrize("raw", ["", "[]", "{", "null", '{"reason":"clear","transcript_path":3}'])
def test_session_end_never_fails(raw):
    assert carry.run_leave(raw) == "{}\n"


def test_secrets_are_redacted_before_anything_is_cut():
    for pad in range(0, 3000, 137):
        got, _ = carry.render([("k" * pad + " token " + SECRET, "set " + SECRET)], carry.MAX_CHARS)
        assert SECRET not in got and "Q7Q7Q7" not in got


def test_long_sessions_shorten_replies_before_requests_and_say_what_is_missing():
    said = [(f"rule {i}: " + "a" * 60, f"reply {i}: " + "b" * 900) for i in range(40)]
    got, n = carry.render(said, carry.MAX_CHARS)
    assert len(got) <= carry.MAX_CHARS and n == 40
    assert all(f"rule {i}: " + "a" * 60 in got for i in range(40))
    got, n = carry.render(said * 20, carry.MAX_CHARS)
    assert len(got) <= carry.MAX_CHARS and 0 < n < 800
    assert f"({800 - n} earlier requests are left out" in got and got.endswith("rule 39: " + "a" * 60)


def test_an_advisory_leaves_less_room_and_never_none(ws, tmp_path):
    end(ws, transcript(tmp_path, *TALK))
    payload = {"source": "clear"}
    assert carry.arrive(payload, str(ws), 100) == ("", 0)        # too little room: nothing, not a torn line


def test_the_installer_registers_the_pair_and_the_command_works(ws, tmp_path):
    from ctx.installer import claude_hook_settings

    hooks = claude_hook_settings(f"{sys.executable} -m ctx")["hooks"]
    (group,) = hooks["SessionEnd"]
    assert group["matcher"] == "clear"
    payload = json.dumps({"reason": "clear", "cwd": str(ws), "transcript_path": str(transcript(tmp_path, *TALK))})
    done = subprocess.run(shlex.split(group["hooks"][0]["command"]), input=payload, capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    assert (done.returncode, done.stdout) == (0, "{}\n")
    assert start(ws)[0]
