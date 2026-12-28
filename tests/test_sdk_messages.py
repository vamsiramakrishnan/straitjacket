"""Agent SDK messages saved as a run."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import pytest

from conftest import make_store, make_ws
from ctx.retrieval import Selector, get, search
from ctx.sdkmessages import record_messages


@dataclass
class TextBlock:
    text: str


@dataclass
class AssistantMessage:
    content: list[Any]
    model: str = "m"


BIG = "\n".join(f"row {i}" for i in range(900)) + "\nneedle in the haystack\n"
STREAM = [
    {"type": "system", "subtype": "init"},
    {"type": "system", "subtype": "status"},
    {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Reading it."},
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cat big.txt", "description": "d"}}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": BIG}]}},
    AssistantMessage([TextBlock("The answer is forty-two.")]),
    {"type": "result", "subtype": "success", "num_turns": 2, "total_cost_usd": 0.01, "is_error": False},
]


def test_a_session_reads_and_searches_like_any_run(state_home, workspace_dir):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    rec = record_messages(store, ws, STREAM, label="find the needle")
    text = get(store, ws, rec.ref + "#stdout", Selector(lines=(1, 20)))
    assert "[3] call Bash: cat big.txt" in text and "[5] assistant: The answer is forty-two." in text
    assert "saved as run:" in text and "row 500" not in text
    assert "[6] end: success · 2 turns · $0.0100" in text
    assert rec.ref in search(store, ws, "runs:", ["forty-two"])
    assert "status" not in text
    # the large tool result is its own run
    assert "needle in the haystack" in search(store, ws, "runs:", ["haystack"])
    assert "runs searched" in (o := search(store, ws, "runs:", ["cmd:find the needle"])) and rec.ref in o


def test_the_messages_themselves_are_kept_whole(state_home, workspace_dir):
    ws = make_ws(workspace_dir)
    store = make_store(ws)
    rec = record_messages(store, ws, STREAM)
    rows = [json.loads(ln) for ln in store.get_blob(store.resolve_id(rec.messages_ref[5:])).decode().splitlines()]
    assert len(rows) == rec.messages == 6
    assert rows[3]["message"]["content"][0]["content"] == BIG
    assert rows[4] == {"type": "assistant", "content": [{"type": "text", "text": "The answer is forty-two."}], "model": "m"}
    assert record_messages(store, ws, STREAM).ref == rec.ref
    with pytest.raises(ValueError):
        record_messages(store, ws, [])


def test_the_python_sdk_records_and_searches(state_home, workspace_dir):
    from ctx.sdk import ToolSession

    async def go():
        session = ToolSession(workspace_dir)
        rec = await session.record_messages(STREAM, label="t")
        return rec, await session.search("runs:", "forty-two"), session.handles

    rec, found, handles = asyncio.run(go())
    assert rec.ref in found and rec.ref in handles
