"""Prompt-injection boundary helpers for untrusted text embedded in LLM prompts.

Stdlib-only and lazy-imported only on LLM prompt construction paths
(:mod:`ctx.agent`, :mod:`ctx.orchestrator`, :mod:`ctx.digest.decision_client`)
so the deterministic hook hot path pays zero import cost.
"""

from __future__ import annotations

import re

_DEFAULT_RESERVED_TAGS = ("instructions", "system", "developer")


def escape_delimiter_tags(text: str, tags: tuple[str, ...]) -> str:
    """Neutralize literal opening/closing XML-style delimiter tags in untrusted text.

    Replaces ``<`` with ``&lt;`` for any case-insensitive ``<tag`` or ``</tag``
    boundary matching ``tags`` plus reserved instruction tags so untrusted
    repository text, command output, or upstream model prose cannot break out
    of a wrapper tag.
    """
    if not text:
        return ""
    all_tags = tuple(dict.fromkeys((*tags, *_DEFAULT_RESERVED_TAGS)))
    if not all_tags:
        return text
    pattern = re.compile(
        r"<(/?(?:" + "|".join(re.escape(t) for t in all_tags) + r")(?=\s|>|/|$))",
        re.IGNORECASE,
    )
    return pattern.sub(r"&lt;\1", text)


def wrap_untrusted(
    tag: str,
    text: str,
    *,
    max_chars: int | None = None,
    inline: bool = False,
    extra_escape_tags: tuple[str, ...] = (),
) -> str:
    """Bound, escape, and wrap untrusted text inside ``<tag>...</tag>``."""
    raw = str(text or "")
    if max_chars is not None and max_chars > 0 and len(raw) > max_chars:
        from ctx.textutil import clip_redacting

        suffix = "... [truncated]"
        if max_chars <= len(suffix):
            raw = clip_redacting(raw, max_chars)
        else:
            raw = clip_redacting(raw, max_chars - len(suffix)) + suffix
    escaped = escape_delimiter_tags(raw, (tag, *extra_escape_tags))
    if inline:
        return f"<{tag}>{escaped}</{tag}>"
    return f"<{tag}>\n{escaped}\n</{tag}>"
