"""Prefix-break check over a recorded sequence of /messages request bodies.

Model-free gate for the cache property the rescue proxy relies on: request N+1
must extend request N, message for message, unless the rewrite declares an epoch
boundary. Borrowed from fx's tests/evals/prompt-cache-ab.ts `prefixBreaks`
(the byte-extension check) and the PrefixStable invariant in its Toolbox spec.

Pure functions, stdlib only, no I/O. Not imported by any hot path.

The comparison is per message and canonical (sorted keys, compact separators,
`cache_control` removed), because the provider parses the envelope itself:
envelope whitespace is not a cache key, while every character inside a message
string is. Envelope-level re-serialisation is real but invisible to that
comparison, so `raw_roundtrip_break` reports it separately instead of letting it
pass silently.
"""

from __future__ import annotations

import json
from typing import Any


def _strip_cache_control(node: Any) -> Any:
    # The marker moves to the newest message every request by design; counting
    # it would flag every healthy pair.
    if isinstance(node, dict):
        return {k: _strip_cache_control(v) for k, v in node.items() if k != "cache_control"}
    if isinstance(node, list):
        return [_strip_cache_control(v) for v in node]
    return node


def canon_messages(body: bytes) -> list[bytes]:
    """One canonical byte string per message of a /messages request body."""
    doc = json.loads(body)
    messages = doc.get("messages") if isinstance(doc, dict) else None
    if not isinstance(messages, list):
        raise ValueError("request body has no messages list")
    return [
        json.dumps(_strip_cache_control(m), sort_keys=True, ensure_ascii=False,
                   separators=(",", ":")).encode("utf-8")
        for m in messages
    ]


def prefix_breaks(requests: list[bytes], epoch_boundaries: set[int] | frozenset[int] = frozenset()) -> list[dict]:
    """Compare each request with its predecessor.

    Returns one entry per problem pair: {"request", "message_index", "reason"} with
    reason "mutated" (an earlier message changed) or "shrunk" (the later request
    lost trailing messages). A pair whose index is in `epoch_boundaries` is not
    compared but is still reported as {"request", "declared": True}, so a declared
    break is visible in the output rather than omitted from it.
    """
    out: list[dict] = []
    prev = canon_messages(requests[0]) if requests else []
    for i in range(1, len(requests)):
        cur = canon_messages(requests[i])
        if i in epoch_boundaries:
            out.append({"request": i, "declared": True})
        else:
            for j, old in enumerate(prev):
                if j >= len(cur):
                    out.append({"request": i, "message_index": j, "reason": "shrunk"})
                    break
                if cur[j] != old:
                    out.append({"request": i, "message_index": j, "reason": "mutated"})
                    break
        prev = cur
    return out


def raw_roundtrip_break(body: bytes) -> bool:
    """True if re-serialising the body with json.dumps would change its bytes.

    This is the serialisation break rescue.py introduces on the first rewritten
    request when the client sent compact JSON; it is reported, not asserted away.
    """
    return json.dumps(json.loads(body), ensure_ascii=False).encode("utf-8") != body
