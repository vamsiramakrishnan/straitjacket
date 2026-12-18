"""Prompt-cache lifetimes: the one source of truth (stdlib only, no imports).

A model request that reuses a prompt prefix within the provider's cache
lifetime pays the cached rate for it; a request after the lifetime pays the
full rate again. Two parts of ctx care:

* the Tier-1 rescue (:mod:`ctx.rescue`) reasons about when a cache entry it
  may rewrite is still warm;
* a blocking wait on a background job (``ctx job <id> --wait``) returns
  within :data:`WAIT_SLICE_S` so the agent's next request lands while its
  prefix is still cached, instead of an unbounded block (or a ``sleep N;
  check`` loop) that lets the cache go cold.

Where the figures come from:

* Anthropic prompt caching: a cache entry lives 5 minutes by default and one
  hour with a ``"ttl": "1h"`` breakpoint, counted from the last request that
  read or wrote it (the figures :mod:`ctx.rescue` has used since it shipped).
* OpenAI prompt caching: :data:`GPT_CACHE_TTL_S` is a "up to 30 minutes"
  class figure, an upper bound and not a guarantee; it was not re-read for
  this module, and nothing here waits on it.
"""

from __future__ import annotations

#: The shortest lifetime a cache entry can have (Anthropic's default
#: five-minute breakpoint).
SHORTEST_CACHE_TTL_S = 300.0
#: The longest lifetime a cache entry can have (Anthropic's ``"1h"`` breakpoint).
LONGEST_CACHE_TTL_S = 3600.0
#: OpenAI's prompt-cache retention upper bound ("up to 30 minutes"; a class
#: figure from the documentation, not a measured or guaranteed lifetime).
GPT_CACHE_TTL_S = 1800.0
#: Seconds past a cache entry's time to live before the cache counts as cold.
#: The lifetime runs from the start of the last request that read or wrote it.
COLD_MARGIN_S = 60.0
#: The default bound on one blocking wait: a margin under the shortest cache
#: lifetime (240 s), so the request that follows a wait still reads the
#: cached prefix.
WAIT_SLICE_S = int(SHORTEST_CACHE_TTL_S - COLD_MARGIN_S)
#: The largest wait slice a configuration may ask for (3540 s): a margin
#: under the longest cache lifetime.
MAX_WAIT_SLICE_S = int(LONGEST_CACHE_TTL_S - COLD_MARGIN_S)

__all__ = [
    "COLD_MARGIN_S", "GPT_CACHE_TTL_S", "LONGEST_CACHE_TTL_S", "MAX_WAIT_SLICE_S",
    "SHORTEST_CACHE_TTL_S", "WAIT_SLICE_S",
]
