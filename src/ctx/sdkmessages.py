"""Agent SDK messages as a saved run.

:func:`record_messages` writes one session's messages as a transcript that is
an ordinary ``run:`` handle, so ``ctx get``, ``ctx search`` (one run or
``runs:``) and ``ctx stats`` read it like any captured output. The messages
themselves are kept beside it, one JSON object a line, as a ``blob:`` handle.

Takes the Claude Agent SDK's message objects or their stream-json form; no
SDK is imported.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ctx.store import Store
from ctx.textutil import clip_redacting, fmt_bytes, short_id
from ctx.workspace import Workspace

#: ``argv[0]`` of a recorded session; the colon keeps it apart from commands.
SESSION_TOOL = "ctx:session"
#: A tool result longer than this is saved as a run of its own and linked.
INLINE_RESULT_BYTES = 2000

_KINDS = {"AssistantMessage": "assistant", "UserMessage": "user", "SystemMessage": "system",
          "ResultMessage": "result", "StreamEvent": "stream_event"}
_BLOCKS = {"TextBlock": "text", "ThinkingBlock": "thinking", "ToolUseBlock": "tool_use",
           "ToolResultBlock": "tool_result"}


#: System messages the transcript names; the rest only stand in the JSON lines.
_TOLD = ("init", "compact_boundary")


@dataclass(frozen=True)
class SessionRecord:
    ref: str            # run:<id>, the transcript
    messages_ref: str   # blob:<id>, the messages as JSON lines
    messages: int
    digest: str


def _plain(value: Any) -> Any:
    """``value`` as JSON-ready data; an SDK dataclass names its ``type``."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        name = type(value).__name__
        body = {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
        body.setdefault("type", _KINDS.get(name) or _BLOCKS.get(name) or name)
        return {k: v for k, v in body.items() if v is not None}
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value if isinstance(value, (str, int, float, bool, type(None))) else str(value)


def _text_of(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(c.get("text", f"({c.get('type', 'item')})") if isinstance(c, dict) else str(c)
                         for c in content)
    return "" if content is None else str(content)


def _call(tool_input: Any) -> str:
    """A tool call's arguments: a lone string bare, anything else as JSON."""
    if isinstance(tool_input, dict):
        main = tool_input.get("command") or (next(iter(tool_input.values())) if len(tool_input) == 1 else None)
        if isinstance(main, str):
            return main
    return json.dumps(tool_input, ensure_ascii=False, sort_keys=True)


def _transcript(store: Store, ws: Workspace, messages: list[dict]) -> str:
    out: list[str] = []
    tools: dict[str, str] = {}
    for n, m in enumerate(messages, 1):
        kind = str(m.get("type"))
        if kind == "result":
            cost = m.get("total_cost_usd")
            out.append(f"[{n}] end: {m.get('subtype', '')} · {m.get('num_turns', 0)} turns"
                       + (f" · ${cost:.4f}" if isinstance(cost, (int, float)) else ""))
            continue
        if kind == "system" and m.get("subtype") in _TOLD:
            out.append(f"[{n}] system: {m['subtype']}")
        if kind not in ("assistant", "user"):
            continue                          # hook, status and partial-text events
        inner = m.get("message")              # stream-json nests the API message
        content = inner.get("content") if isinstance(inner, dict) else m.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": _text_of(content)}]
        for b in blocks:
            if not isinstance(b, dict):
                continue
            what = b.get("type")
            if what == "text":
                out.append(f"[{n}] {kind}: {b.get('text', '')}")
            elif what == "tool_use":
                tools[str(b.get("id"))] = str(b.get("name"))
                out.append(f"[{n}] call {b.get('name')}: {_call(b.get('input'))}")
            elif what == "tool_result":
                text = _text_of(b.get("content"))
                label = "error" if b.get("is_error") else "result"
                size = len(text.encode("utf-8", "replace"))
                if size > INLINE_RESULT_BYTES:
                    from ctx.digest import digest_output

                    _, rid = digest_output(store, ws, tools.get(str(b.get("tool_use_id")), "tool"),
                                           text.encode("utf-8", "replace").decode("utf-8"),
                                           is_error=bool(b.get("is_error")))
                    text = f"{fmt_bytes(size)} saved as run:{rid}"
                out.append(f"[{n}] {label}: {text}")
    return "\n".join(out) + "\n"


def record_messages(store: Store, ws: Workspace, messages: Iterable[Any], *,
                    label: str = "") -> SessionRecord:
    """Save ``messages`` and return where. The same messages under the same
    label are the same record."""
    from ctx.digest import render_run_digest, synthesize_manifest
    from ctx.digest.compact import layout

    plain = [p for p in (_plain(m) for m in messages) if isinstance(p, dict)]
    if not plain:
        raise ValueError("no messages to record")
    raw = "".join(json.dumps(p, ensure_ascii=False, sort_keys=True) + "\n" for p in plain)
    blob = store.put_blob(raw.encode("utf-8", "replace"))
    text = _transcript(store, ws, plain).encode("utf-8", "replace").decode("utf-8")
    failed = any(p.get("type") == "result" and p.get("is_error") for p in plain)
    argv = [SESSION_TOOL] + ([clip_redacting(" ".join(label.split()), 200, ws.config.redaction)] if label.strip() else [])
    manifest = synthesize_manifest(store, ws, SESSION_TOOL, text, "", is_error=failed, argv=argv)
    manifest["messages"] = {"blob": f"sha256:{blob}", "count": len(plain)}
    digest, final = render_run_digest(store, ws, manifest, focus="", record_delivery=False)
    rid = str(final["id"]).removeprefix("sha256:")
    return SessionRecord(ref=f"run:{short_id(rid)}", messages_ref=f"blob:{short_id(blob)}",
                         messages=len(plain), digest=layout(ws, digest))
