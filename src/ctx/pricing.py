"""Host-neutral model pricing.

None of the supported hosts' SDKs expose per-model dollar pricing — they
report token *usage* (Antigravity ``UsageMetadata``, Anthropic/OpenAI usage
blocks). Dollar cost is therefore ``usage x price``, and the price comes from
published, refreshable pricing pages — not from any SDK. This module keeps
that price table as *data* (``ctx/data/model-prices.json``), matched to a
session's model by tier token, so adding a host or repricing a tier is an
edit to a JSON file, never a code change.

Two rules keep it honest and host-neutral:

1. **Prefer host-reported cost.** When a host computes the real spend
   (Claude Code's status line ``cost.total_cost_usd``), use it verbatim; the
   table is only for hosts that report usage but not dollars.
2. **Match on tier tokens, not substrings.** ``mini`` must match
   ``gpt-5-mini`` and ``gpt-4o-mini-2024`` but not ``gemini-3-pro`` — the
   real collision this rule exists to prevent, and one a plain substring
   test gets wrong. The rule is a LETTER boundary: a tier token may sit
   between any non-letters, so ``mini`` does match a contrived
   ``ge-mini-3-pro``. That is deliberate and not fixable by a stricter
   segment rule without also breaking ``gpt-4o-mini-2024`` — distinguishing
   the two needs vendor knowledge, not lexing. An earlier version of this
   docstring used ``ge-mini-3-pro`` as the counter-example, which no
   boundary rule can satisfy; the example was wrong, not the matcher.
   The same letter-boundary rule
   the engagement lean-model matcher uses. Entry order is specific->general;
   the first tier token that matches wins.

Long-context rate cards (a higher rate above some prompt size, e.g. Haiku 5.5
above 100K tokens) are data too: a row may carry a ``long_context`` object. The
card is chosen by the prompt size of ONE request (input + cache creation +
cache read tokens), so it is exact only where per-request usage exists:
:func:`cost_usd_request` / :meth:`Price.cost_usd_request`, used by the
scorecard (``ctx stats --session``) on the proxy's ``wire.jsonl`` rows.
Aggregate usage (session totals, host result envelopes, status-line payloads)
carries no per-request prompt size. With a request count,
:meth:`Price.cost_usd_aggregate` estimates the long-card share by assuming the
prompts grew evenly up to about the cached prompt size (the cache-write
total, since a cached session writes each prompt token about once), or in
even steps from about zero when the usage has no cache tokens, and its
caveat bounds the error; without one, it and :func:`cost_usd` use the base
rates, and :meth:`Price.long_context_caveat` says the figure may be low and by
how much at most. Two sites show these caveats by name: the usage summary's
``pricing_caveats`` (either kind) and ``ctx gain`` (the base-rate kind: it
has no request count). The status line, where a host reports no dollar cost
(Antigravity payloads, Codex rollout summaries), prices its totals with
:func:`cost_usd` at base rates and marks the figure only with its ``~``: it
shows no caveat.

Overridable per repo: a ``.ctx-prices.json`` at the workspace root, on the
same schema, replaces or extends rows — published prices go stale, and a
repo on negotiated rates should be able to say so. That file is the *only*
override seam. ``ctx.toml`` deliberately has no ``[pricing]`` block: it
carries repository policy (budgets, guard, scopes), while a price table is
vendor data on a versioned schema, and one override mechanism beats two
with a precedence rule between them. Every entry point fails open to the
vendor-neutral fallback so a cost estimate can never crash a session.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = "ctx.model-prices/v1"
_DATA_NAME = "model-prices.json"
_REPO_OVERRIDE = ".ctx-prices.json"

# Vendor-neutral fallback used only if the shipped data file is unreadable
# (packaging mishap) or a model matches nothing. Standard mid-tier shape so an
# unknown model is never priced at zero (which would read as "free").
_EMBEDDED_FALLBACK = {
    "vendor": "unknown",
    "tier": "unknown",
    "in": 3.0,
    "out": 15.0,
    "cache_write": 3.75,
    "cache_read": 0.30,
    "source": "",
}


@dataclass(frozen=True)
class LongContext:
    """A second rate card for requests whose prompt exceeds a size threshold.

    A prompt of exactly ``above_prompt_tokens`` stays on the base card; one
    token more uses this card. "Prompt" is ``input + cache_creation +
    cache_read`` tokens of a single request."""

    above_prompt_tokens: int
    input: float
    output: float
    cache_write: float
    cache_read: float
    source: str = ""


@dataclass(frozen=True)
class Price:
    """Per-1M-token published list prices for one model tier."""

    match: str
    vendor: str
    tier: str
    input: float
    output: float
    cache_write: float
    cache_read: float
    source: str = ""
    long_context: LongContext | None = None
    # The row carried a ``long_context`` value that could not be parsed (a bad
    # repo ``.ctx-prices.json`` override): base rates apply, and the caveat says so.
    long_context_malformed: bool = False

    def cost_usd(
        self,
        *,
        input_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        output_tokens: int = 0,
    ) -> float:
        """Dollar cost of a token-usage breakdown at this tier's list prices.
        Token categories are priced independently (cache reads are cheap,
        cache writes carry a premium) exactly as the vendors bill them."""
        return (
            input_tokens * self.input
            + cache_read_tokens * self.cache_read
            + cache_write_tokens * self.cache_write
            + output_tokens * self.output
        ) / 1_000_000

    def cost_usd_request(
        self,
        *,
        input_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        output_tokens: int = 0,
    ) -> float:
        """Cost of ONE request. Like :meth:`cost_usd`, but when the row has a
        ``long_context`` card and this request's prompt
        (input + cache write + cache read) is strictly above its threshold, the
        long card prices every category of the request."""
        lc = self.long_context
        prompt = input_tokens + cache_read_tokens + cache_write_tokens
        if lc is None or prompt <= lc.above_prompt_tokens:
            return self.cost_usd(
                input_tokens=input_tokens, cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens, output_tokens=output_tokens,
            )
        return (
            input_tokens * lc.input
            + cache_read_tokens * lc.cache_read
            + cache_write_tokens * lc.cache_write
            + output_tokens * lc.output
        ) / 1_000_000

    def cost_usd_aggregate(
        self,
        *,
        input_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        output_tokens: int = 0,
        requests: int = 0,
    ) -> tuple[float, str]:
        """``(cost, caveat)`` for AGGREGATE usage over ``requests`` requests.

        Without a ``long_context`` card this is :meth:`cost_usd` and no caveat.
        With one, per-request prompt sizes are unknown, so the long-card share
        is estimated. The largest prompt is taken to be about the cache-write
        total plus one request's uncached input (with prompt caching, which
        Claude Code always uses, each prompt token is written to the cache
        about once), kept between the mean and twice the mean prompt per
        request; the prompts are assumed to have grown evenly (linearly) up to
        it, the way a session's prompt grows with its transcript from its
        system prompt. A session that read from the cache but wrote none reads
        as flat, every prompt at the mean. Usage with no cache tokens at all
        (caching off, or a host that does not report it) says nothing about
        the largest prompt, so its prompts are assumed to have grown in even
        steps from about zero (one request is its own prompt, exactly).

        Where it is off, measured on synthetic Claude Code sessions against
        Haiku 5.5's 5x card: a cached session whose prompt grows evenly across
        the threshold lands within 15% of the per-request sum from about 30
        requests, 0.7x to 1.4x at 10, and 0.5x to 1.6x at 5. One that jumps
        across it (many small prompts, then a few large ones) can read as low
        as about 0.4x. A cached session that never passes the threshold is
        exact unless its largest prompt is within about one request's
        uncached input of it (up to about 1.3x high there), or its cache was
        rewritten whole after an expiry, which inflates the cache-write total
        (up to about 4x high). Without cache tokens nothing anchors the
        largest prompt: such sessions read from about 0.3x to about 4x.
        The caveat bounds every case: each
        token costs between its base and long rate either way, so the exact
        figure is within the rate ratio of the estimate, in either direction.
        With ``requests`` unknown (0) the base card is used and the caveat
        says the figure may be low, and by how much at most. Per-request usage
        (the scorecard, ``ctx stats --session``) is exact."""
        kw = dict(
            input_tokens=input_tokens, cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens, output_tokens=output_tokens,
        )
        lc = self.long_context
        if lc is None or requests <= 0:
            return self.cost_usd(**kw), self.long_context_caveat()
        # The largest prompt: every token written to the cache about once, plus
        # the last request's uncached tail. Clamped, because a straight line
        # that starts at zero or more peaks between the mean and twice the
        # mean: cache-expiry rewrites can push the writes past twice the mean
        # (growth from about zero is then assumed), and cache reads with no
        # writes leave the mean (a flat session). Assuming growth from zero
        # for every session priced one that started at its system prompt and
        # never passed the threshold up to 4x high. With no cache tokens at
        # all there is no anchor, and an agent session still grows, so growth
        # from zero is assumed: a flat guess priced a session that grew from
        # 0 to 200K uncached at a quarter of its cost.
        prompt = input_tokens + cache_read_tokens + cache_write_tokens
        mean = prompt / requests
        if cache_write_tokens > 0 or cache_read_tokens > 0:
            top = min(2 * mean, max(mean, cache_write_tokens + input_tokens / requests))
        else:
            # n prompts in even steps from about zero: the smallest is top / n,
            # so one request is its own prompt (exact) and many approach 2x.
            top = 2 * mean * requests / (requests + 1)
        start = 2 * mean - top  # the smallest prompt, so the mean stays put
        # Prompts p spread evenly over [start, top]. With T the threshold, the
        # share of REQUESTS above T is (top - T) / (top - start), and the share
        # of prompt TOKENS above T (the integral of p from T to top over the
        # integral from start) is (top**2 - T**2) / (top**2 - start**2). Prompt
        # tokens take the token share; output tokens are billed on the card of
        # the request that produced them, so they take the request share. A
        # growing session gets a continuous estimate: one request more or
        # less cannot move the whole aggregate between cards. A flat one
        # (top == start) is all on one card, which is exact for it.
        t = lc.above_prompt_tokens
        if not (math.isfinite(top) and math.isfinite(start)):
            # A corrupt total (JSON Infinity): the figure is not finite either
            # way, and inf - inf must not turn it into nan.
            token_share = request_share = 1.0
        elif t >= top:
            token_share = request_share = 0.0
        elif t <= start:
            # Also a repo card with a negative threshold: every prompt is above.
            token_share = request_share = 1.0
        else:
            # start < t < top, so 0 <= s < u < 1: no division by zero. Scaled
            # by top so a total past 1e154 cannot overflow top * top to inf.
            u, s = t / top, start / top
            token_share = (1 - u * u) / (1 - s * s)
            request_share = (1 - u) / (1 - s)
        prompt_base = (
            input_tokens * self.input
            + cache_read_tokens * self.cache_read
            + cache_write_tokens * self.cache_write
        )
        prompt_long = (
            input_tokens * lc.input
            + cache_read_tokens * lc.cache_read
            + cache_write_tokens * lc.cache_write
        )
        cost = (
            _mix(prompt_base, prompt_long, token_share)
            + _mix(output_tokens * self.output, output_tokens * lc.output, request_share)
        ) / 1_000_000
        # No request count in the text: one caveat per model, however many
        # attempts a usage summary folds together.
        return cost, (
            f"{self.match}: long-context rate card estimated for aggregate usage, "
            f"assuming prompts grew evenly up to about the cached prompt size (from "
            f"about zero without cache tokens): the exact figure can be up to "
            f"{self.long_context_ratio():g}x higher or lower "
            f"(per-request figures, ctx stats --session, are exact)"
        )

    def long_context_ratio(self) -> float:
        """The largest long-card / base-card rate ratio (1.0 without a card)."""
        lc = self.long_context
        if lc is None:
            return 1.0
        pairs = (
            (lc.input, self.input), (lc.output, self.output),
            (lc.cache_write, self.cache_write), (lc.cache_read, self.cache_read),
        )
        return max([1.0] + [hi / lo for hi, lo in pairs if lo > 0])

    def long_context_caveat(self) -> str:
        """Named caveat for a site that prices AGGREGATE usage at this row's
        base rates although the row has a long-context card (no request count
        to estimate the long-card share from); "" otherwise. Each token costs
        at least its base rate, so the figure can only be low, by at most the
        rate ratio. The one wording for :meth:`cost_usd_aggregate` without a
        request count and for ``ctx gain``."""
        if self.long_context_malformed:
            return f"{self.match}: malformed long_context card ignored, base rates used"
        if self.long_context is None:
            return ""
        return (
            f"{self.match}: long-context rate card not applied (request count unknown), "
            f"aggregate usage rated at base rates: may be up to "
            f"{self.long_context_ratio():g}x low"
        )


def _mix(base: float, long: float, share: float) -> float:
    """``base`` and ``long`` weighted by ``share``, the long card's part.
    A share of exactly 0 or 1 takes one figure alone, so an infinite total
    on the other side cannot turn the figure into ``0 * inf = nan``."""
    if share <= 0:
        return base
    if share >= 1:
        return long
    return (1 - share) * base + share * long


def _usable_rates(*rates: float) -> bool:
    # float() accepts "inf", "nan" and "-1"; none of them is a price, and an
    # infinite or negative rate would put inf, nan or a refund on the bill.
    return all(math.isfinite(r) and r >= 0 for r in rates)


def _long_context_from_row(row: dict[str, Any]) -> LongContext | None:
    lc = row.get("long_context")
    if not isinstance(lc, dict):
        return None
    try:
        card = LongContext(
            above_prompt_tokens=int(lc["above_prompt_tokens"]),
            input=float(lc["in"]),
            output=float(lc["out"]),
            cache_write=float(lc["cache_write"]),
            cache_read=float(lc["cache_read"]),
            source=str(lc.get("source", "")),
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return None  # malformed card: the row keeps its base rates
    if not _usable_rates(card.input, card.output, card.cache_write, card.cache_read):
        return None
    return card


def _usable_price(row: dict[str, Any]) -> Price | None:
    """The row as a :class:`Price`, or None when its base rates are not
    prices (a missing rate, ``"TBD"``, ``null``, an int too large for a
    float, a negative or non-finite number). Such a row is skipped, never raised on: a typo in a
    repo's ``.ctx-prices.json`` must not fail ``ctx stats --session`` or
    silently drop the session-end scorecard."""
    if any(key not in row for key in ("in", "out", "cache_write", "cache_read")):
        # A missing rate read as $0 and counted as priced: a repo row with
        # only in and out billed every cache token at nothing.
        return None
    try:
        price = _price_from_row(row)
    except (TypeError, ValueError, OverflowError):
        return None
    if not _usable_rates(price.input, price.output, price.cache_write, price.cache_read):
        return None
    return price


def _price_from_row(row: dict[str, Any]) -> Price:
    lc = _long_context_from_row(row)
    return Price(
        match=str(row.get("match", "")),
        vendor=str(row.get("vendor", "unknown")),
        tier=str(row.get("tier", "unknown")),
        input=float(row.get("in", 0.0)),
        output=float(row.get("out", 0.0)),
        cache_write=float(row.get("cache_write", 0.0)),
        cache_read=float(row.get("cache_read", 0.0)),
        source=str(row.get("source", "")),
        long_context=lc,
        long_context_malformed=lc is None and row.get("long_context") is not None,
    )


def _shipped_data_path() -> Path:
    """The bundled price table. ``Path(__file__).with_name('data')`` resolves
    to ``ctx/data`` in both a source checkout (``src/ctx/data``) and an
    installed wheel (force-included ``ctx/data``)."""
    return Path(__file__).with_name("data") / _DATA_NAME


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None
    except Exception:
        return None


class _RepoRow(dict):
    """A row from the repo's ``.ctx-prices.json``. The type is the marker, not
    a key, so dumping the table as JSON shows exactly the rows the user wrote.
    :func:`price_match` trusts these rows as written: a repo that prices a
    family (``claude``, ``deepseek``) has priced every version of it."""


def load_table(workspace_root: Path | str | None = None) -> dict[str, Any]:
    """Shipped table, then repo override merged on top. The override's rows
    are tried *before* the shipped rows (repo wins), and an override
    ``fallback`` replaces the shipped one. Never raises."""
    shipped = _read_json(_shipped_data_path()) or {}
    models = list(shipped.get("models") or [])
    fallback = dict(shipped.get("fallback") or _EMBEDDED_FALLBACK)

    if workspace_root is not None:
        override = _read_json(Path(workspace_root) / _REPO_OVERRIDE)
        if override:
            # A row that is not an object cannot be priced; dropping it here
            # keeps price_match from failing on it.
            raw = override.get("models")
            rows = raw if isinstance(raw, list) else []
            models = [_RepoRow(r) for r in rows if isinstance(r, dict)] + models
            # An override fallback that is not a price ({"in": "TBD"}) keeps
            # the shipped one, as a bad override row falls through to the next.
            fb = override.get("fallback")
            if isinstance(fb, dict) and _usable_price(fb) is not None:
                fallback = dict(fb)

    if not models and not shipped:
        # Shipped data unreadable: still return a usable one-row table.
        fallback = dict(_EMBEDDED_FALLBACK)
    return {"models": models, "fallback": fallback}


_PROVIDER_PREFIX = re.compile(r"^.*/")
_DOTTED_VERSION = re.compile(r"(?<=\d)\.(?=\d)")


def _normalize(model_id: str) -> str:
    """Canonical form for comparing a row's ``match`` with a session's model id.

    Ids reach us as ``claude-opus-5-5``, ``claude-sonnet-5[1m]``, the gateway
    form ``anthropic/claude-sonnet-5.5`` and hosts.py's dotted
    ``claude-sonnet-4.6``. Both sides pass through here, so a Gemini row written
    with dots still matches a dotted id and a hyphenated Claude row matches
    either spelling."""
    low = (model_id or "").lower().strip()
    low = _PROVIDER_PREFIX.sub("", low)
    if low.endswith("[1m]"):
        low = low[: -len("[1m]")]
    return _DOTTED_VERSION.sub("-", low)


def _token_matches(tag: str, model_low: str) -> bool:
    tag = _normalize(tag)
    if not tag:
        return False
    model_low = _normalize(model_low)
    # A match ending in a digit must not run into the next one: `claude-opus-5`
    # is not `claude-opus-55`. Letters already bound the other cases.
    tail = r"(?!\d)" if tag[-1].isdigit() else ""
    return bool(re.search(rf"(?<![a-z]){re.escape(tag)}(?![a-z]){tail}", model_low))


def price_match(
    model: str, *, table: dict[str, Any] | None = None,
    workspace_root: Path | str | None = None,
) -> tuple[Price, bool]:
    """Like :func:`price_for`, but also says whether a real row matched.

    ``matched`` is False when the dollar figure is a guess, so callers surface
    an explicit "unpriced" signal instead of presenting it as a price:

    - the model fell through to the vendor-neutral fallback; or
    - a versioned id (one with a digit, such as a future ``claude-opus-6``)
      matched only a generic, unversioned SHIPPED family row (``opus``,
      ``gpt``). That row's price is returned, but it is an old list price for
      some other version, not this one's. A family row from the repo's
      ``.ctx-prices.json`` is the user's own price for that family, so it
      counts as matched; or
    - a matching row's rates were not prices (``"in": "TBD"``). The row is
      skipped and matching goes on, so a later row or the fallback prices
      the model, but not at the price that row meant to set.

    Never raises on a bad row (the module's fail-open promise)."""
    tbl = table if table is not None else load_table(workspace_root)
    skipped = False
    if (model or "").strip():
        for row in tbl.get("models") or []:
            match = str(row.get("match", ""))
            if _token_matches(match, model):
                price = _usable_price(row)
                if price is None:
                    skipped = True
                    continue
                guess = not isinstance(row, _RepoRow) and _is_generic_guess(match, model)
                return price, not (guess or skipped)
    fallback = _usable_price(tbl.get("fallback") or _EMBEDDED_FALLBACK)
    return fallback or _price_from_row(_EMBEDDED_FALLBACK), False


def _is_generic_guess(row_match: str, model: str) -> bool:
    """True when an unversioned family row stands in for a versioned id."""
    return not any(ch.isdigit() for ch in row_match) and any(
        ch.isdigit() for ch in _normalize(model)
    )


def price_for(
    model: str, *, table: dict[str, Any] | None = None,
    workspace_root: Path | str | None = None,
) -> Price:
    """Resolve the price tier for a model id. First tier token that matches on
    letter boundaries wins (entries are ordered specific->general); no match
    returns the vendor-neutral fallback. Case-insensitive, host-neutral."""
    return price_match(model, table=table, workspace_root=workspace_root)[0]


def cost_usd(
    usage: dict[str, int], model: str, *,
    table: dict[str, Any] | None = None,
    workspace_root: Path | str | None = None,
) -> float:
    """Dollar cost of a usage breakdown for ``model``. ``usage`` keys:
    ``input``, ``cache_read``, ``cache_write``, ``output`` (missing = 0)."""
    p = price_for(model, table=table, workspace_root=workspace_root)
    return p.cost_usd(
        input_tokens=int(usage.get("input", 0) or 0),
        cache_read_tokens=int(usage.get("cache_read", 0) or 0),
        cache_write_tokens=int(usage.get("cache_write", 0) or 0),
        output_tokens=int(usage.get("output", 0) or 0),
    )


def cost_usd_request(
    usage: dict[str, int], model: str, *,
    table: dict[str, Any] | None = None,
    workspace_root: Path | str | None = None,
) -> float:
    """Dollar cost of ONE request's usage for ``model``, applying the row's
    long-context card when the request's prompt is above its threshold. Use
    only with per-request usage. Aggregates go through
    :meth:`Price.cost_usd_aggregate` (an even-growth estimate of the long-card
    share given a request count, base rates without one) or :func:`cost_usd`
    (base rates)."""
    p = price_for(model, table=table, workspace_root=workspace_root)
    return p.cost_usd_request(
        input_tokens=int(usage.get("input", 0) or 0),
        cache_read_tokens=int(usage.get("cache_read", 0) or 0),
        cache_write_tokens=int(usage.get("cache_write", 0) or 0),
        output_tokens=int(usage.get("output", 0) or 0),
    )


__all__ = [
    "SCHEMA", "LongContext", "Price", "load_table", "price_for", "price_match",
    "cost_usd", "cost_usd_request",
]
