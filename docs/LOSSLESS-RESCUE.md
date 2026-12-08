<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/docs/lossless-rescue.svg">
  <img src="https://raw.githubusercontent.com/vamsiramakrishnan/straitjacket/main/assets/readme/docs/lossless-rescue-light.svg" width="100%" alt="Lossless mid-session rescue — the rewriting proxy's last edge, without its costs. Mechanism thesis, shipped.">
</picture>

<sub><a href="README.md">« straitjacket / docs</a></sub>

# Lossless mid-session rescue: taking the rewriting proxy's last edge, without its costs

> **Design & internals — not product documentation.** This doc explains *why* a
> mechanism exists and how it was reasoned out; it may describe an idea before it
> ships or record one that was rejected. For what the product does **today**,
> prefer [`spec/`](../spec/) and the [changelog](../CHANGELOG.md), and read any
> status label literally. New to the vocabulary? Read
> [How it works](HOW-IT-WORKS.md) and [Concepts](CONCEPTS.md) first.

**The gap.** All our gates are forward-looking: they prevent bloat at birth,
entry, and emission, but cannot un-spend a transcript that is already
large. A rewriting proxy (Headroom) can — that was its one structural
advantage left after the 2026-07-18 benchmarks (it held S4:haiku to 37%
window vs our 51%, measured at the wire). Its price, also measured: 12–16
point cache-hit deficit, 3–6× ongoing cache-creation, silent evidence
destruction (the quiet-needle drop), and a per-request latency tax.

**Hypotheses tested before building:**

- **H-A — one-shot beats per-request.** If elision happens as a frozen,
  deterministic *epoch* at a threshold crossing (instead of varying
  compression on every request), the cache is re-bought once at the smaller
  size and stays stable afterward. T2 simulation with measured prices and
  real S4 wire shapes (100k transcript, 27k elidable, 40 remaining
  requests): epoch rescue nets **+$0.05** on sonnet where per-request
  rewriting pays **$0.90** in churn — ~18× less overhead — and frees 13.5%
  of the window ≈ **18 turns of lossless runway** at the measured
  1.5k/request growth. Confirmed; this is the shipped design.
- **H-B — checkpoint-anchored host compaction** (nudge `ctx checkpoint`
  before the host's own lossy compaction): complementary, prompt-level,
  kept as skill doctrine rather than a mechanism.
- **H-C — rescue is rarely needed.** Real harnessed sessions peaked at 51%
  (S4) and 48% (overhaul round) — the gates do most of the work. Confirmed:
  rescue ships **disabled by default** (`--rescue-pct 0`), an explicit
  Tier-1 opt-in, so the Tier-0 observer's byte-exact invariant is untouched.

**The mechanism (`ctx.rescue`, v0.10.0; edit-aware supersession added 2026-11-29):**
when a conversation's fullness of the working budget (the context window, at
most 200K tokens by default; see `CTX_WORKING_BUDGET_TOKENS` in
[CONFIGURATION.md](CONFIGURATION.md)) crosses the opt-in threshold, one epoch
freezes a deterministic elision set covering both `tool_result` blocks (older
than the most recent 6 and larger than 1 KiB, plus superseded pre-edit `Read`
results down to 512 B and resolved failed edit errors) and bulky/superseded edit
`tool_use` inputs (`Write.content`, `Edit`/`MultiEdit`, `replace_file_content`,
`apply_patch`, `ctx_edit`). From then on, every request (the client keeps
resending the full original transcript; it is never aware) is rewritten by the
same pure function to a byte-identical prefix. Further crossings latch further
epochs; sets only grow, up to the cap below; state survives restarts
(`rescue.json` persists `elide_ids` and `elide_tool_use_ids`, each block id
mapped to the epoch that froze it). Fullness is the conversation's own: the
prompt size its last response reported (not one answering a request some of
whose blocks went as they came because their archive could not be written),
while the request extends the one that response answered, or else an estimate
of the request as it will be sent (messages at about 4 characters a token, frozen blocks at their stub size,
images at about what a full-size one is billed, documents by their size, tools
marked `defer_loading` left out). So a proxy restarted under a resumed session, a model switch or a
rewound branch is not taken for fuller than it is. The proxy notes a response's fullness
before the client has the end of it, so a request sent the moment the last one
ended reads it. A subagent's requests never read the main
session's fullness, nor the other way round. Through 1.3.3 the proxy used
whichever conversation had answered last.

Blocks are frozen by id (a `tool_result`'s `tool_use_id`, an edit `tool_use`'s
`id`), not by position. Through 1.3.3 the sets held positions, which every
conversation has: a subagent's requests, or the next session in the same
workspace, had the blocks at those positions elided as well (their own bytes
were archived, so nothing was lost), under notes planned for other blocks,
such as "superseded by later edit" on a result nothing superseded. Ids belong
to one conversation, so a frozen set elides only the blocks it was planned on. An id that appears more than once in a transcript is never
frozen. A `rescue.json` written by an older version is not reapplied; the proxy
says `degraded_reason = rescue_state_legacy_ordinals_ignored` once, and the
client still holds every original block, so nothing is lost. The sets keep at
most 20,000 ids each, dropping the oldest epochs' ids first (a conversation that
still holds a dropped id gets that block back verbatim, at the cost of one cache
rebuild, and the proxy says `rescue_frozen_ids_pruned`). For explicit cache-reset handoffs,
`compact_transcript_edits(...)` runs one-shot compaction and
`ctx.checkpoint.create_checkpoint(..., edit_diffs=...)` pins compact diff blobs
against GC.

**The break-even trigger (opt-in, `--rescue-break-even`).** The threshold
trigger does nothing until the working budget is T% full, so dead content sits
in the prompt, re-read on every request, for most of a session: a `Read`
superseded by a later edit of the same file or a later `Read` of all of it (not
one with an offset, a limit or a PDF page range), the payload of a `Write` or `Edit`
a later edit superseded, a failed edit and its error once a later edit of that
file succeeded. Eliding it is not free. The API caches a prompt by prefix, and
a stub changes the prompt from its block on, so the request that opens the
epoch writes everything after that block to the cache again. Worse, a request
reads only a cache entry that ends at most 20 positions before its own end (a
run of `tool_use` blocks counts as one position, and so does a run of
`tool_result` blocks). A change deeper than that leaves no entry it can read,
and the whole conversation is written again.

So `--rescue-break-even` opens an epoch only when it pays. For a cut at message
c (eliding every candidate block from c on), in units of one cached token read:

    net = H·D − ((P[h0] − P[h] − D)·r + (P[h] − P[h0]))

D is the tokens the epoch removes, each block sized as the stub or compacted
edit it would be sent as. A block that would not shrink, such as a MultiEdit
whose entries are each shorter than their diff summary, is no candidate at
all, except a resolved failed edit: it is elided for what it says, whatever
its size, so one that grows counts against D. H = min(assistant turns so far, 50) is the
number of later requests credited with reading D fewer tokens; h0 is the
cache entry the request would read without the epoch (the newest that may
live within reach of one of its breakpoints or of its end), h the one it
reads with it (the newest at or before c that surely lives within reach of
one of its breakpoints: a breakpoint past the cut still finds an entry before
it); P[x] is the prompt's
tokens up to entry x; r is the model's cache write price over its read price,
from the price table (with 5-minute caching: 25 for Sonnet 5.5 and Opus 5.5,
12.5 for Haiku 5.5, 50 for Fable 5.2; a 1-hour write costs twice the input
price, so 40 for Sonnet 5.5). A model the table does not know, or a row
with no cache read price, is charged at least the table's highest ratio for
the lifetime written: 50 for five minutes, 80 for an hour (Fable 5.2's). The first term is what the epoch saves
later; the second is what this request writes instead of reading. Of the cuts
that pay, the one that pays most is taken, so a deep dead block waits while a
shallow one goes. A request writes nothing past its last breakpoint: when
that lies before h0, a cut that kills h0 is not taken, since its cost falls on
the transcript's next request, whose breakpoints are not known yet.

The proxy keeps, for each conversation (its model and first message), the
cache entries its recent requests left: one at each message a request puts a
breakpoint on (a top-level `cache_control` puts it on the last message), with
that breakpoint's lifetime (5 minutes, or 1 hour for `ttl: 1h`) and the time a
request last wrote or read it. Each entry also carries two identities. One is
of the whole conversation up to its end as the proxy sends it (where a
breakpoint sits, and whether a prompt or a tool result is a string or one text
block, are left out), so transcripts that share a first message, such as two
subagents given the same prompt, each count only their own entries, even where
they hold the same message at the same place. A frozen block the proxy sends as
a stub counts as that stub, under the note it carries: a fork from before the
call that made the block dead sends it as it is, and one that froze it under
another note sends that note, so neither shares an entry with a branch that
sends the first stub. The other is a fingerprint of what the request sends that
invalidates every message entry when it changes: its tool definitions (those
loaded with `defer_loading` aside), system prompt, `tool_choice`, thinking
setting, effort (`output_config`) and `speed`, and how many images and
citation-enabled blocks its messages hold as sent (one in a result sent as a
stub does not count). An entry written under another fingerprint counts for
none of the request's reads (it may still bound the cut; see below). So stubbing an image rebuilds every message entry written since it
came: only a cold epoch or the ceiling stubs one. That request reads none of
those entries, and its own are recorded under the prompt as sent, which is
also the prompt of the entries written before the image came. A stub's text
does not depend on where the client puts a breakpoint inside the result, and
a result that is one text block reads as its string, so moving a breakpoint
never changes a stub already sent. A breakpoint nested in a result sent as a
stub moves onto the stub block, unless that block has one of its own
(`"cache_control": null` is none), so the entry it asks for is still written.

Frozen ids are stubbed whatever the model or fingerprint, so after an epoch
the entries past its cut match no request that sends its stubs: not the
transcript's own, not those of a fork that holds the blocks it froze, and not
those of the same transcript sent under another model (a plan step, a `/model`
switch) or another fingerprint (a one-turn change of thinking or
`tool_choice`). They still match a branch that sends those blocks as they are,
which may still read them. A request under another model or fingerprint,
which may come, rebuilds what the cut killed of its entries. So while one may
still read an entry of the transcript within reach of the request's end or its
breakpoints, no cut before that entry is taken, and the cache is not cold.
Such an entry may be:

- a tracked entry of the transcript, written under another model or
  fingerprint but with the request's count of images and citation-enabled
  blocks, that may still live, or one such entry the proxy dropped from this
  model's conversation while it may live; past the 1,024 it remembers, any
  end up to the newest of one it forgot under another fingerprint (past 256
  fingerprints, under any), the request's own included, until none could
  live. One written under another count
  serves no request that continues the transcript (images and citations only
  come with its messages, and go with a stub), only a branch without them,
  which nothing else prices either: so the request that brings an image,
  which reads nothing, takes its cut freely;
- one another model's conversation never saw (a span), or, if that
  conversation is in doubt, one at the transcript's previous request, or at
  the newest request that conversation sent if that is older (no entry it
  dropped ends past it), or at any of the request's breakpoints before that
  point (an entry it dropped may end at one, in reach where that point is
  not);
- the same, while a conversation the proxy dropped may still hold a live
  entry: another model's, or this model's own if it held one under another
  fingerprint; but at any end up to the newest request it sent, the request's
  own included, for the guess does not know its requests and it may have sent
  this very one (a retry under another model). Past 4,096 such conversations,
  the transcript's previous request, or a breakpoint before it, while any of
  them may. Of the 64 conversations it keeps, the proxy
  drops one nothing of which may live first, then one that shares its first
  message with no other (a helper call, a subagent), and only then one model's
  conversation of a transcript another model also sends; never one with a
  request in flight, whose entries are known only once it is sent;
- anything within reach of where the proxy first saw the transcript part way
  through, until the proxy has run longer than an hour: it cannot tell which
  model wrote the entries it never saw from before it started. A resumed
  session therefore waits about 20 positions before cutting below that point
  in the proxy's first hour. Past that hour, another model's from before it
  started have died, and one lives only where a request through the proxy
  read it since, which keeps it alive: so it still bounds the cut of a request
  under another fingerprint while a request under a fingerprint other than the
  request's may have read it within the last hour plus 60 s (past 16
  fingerprints, any).

The ceiling takes its plan regardless.

What the proxy drops or never saw can only make an epoch look dearer:

- **May any of its tracked entries still live?** This is answered for the
  whole conversation, not entry by entry. The proxy keeps the time of the
  last request that carried a message breakpoint (it may have read or written
  any entry within reach) and the longest lifetime an entry may have. Once
  longer than that lifetime plus 60 s has passed, none may live, whatever
  transcript or fingerprint wrote it.
- **May a transcript hold entries the proxy never saw?** One none of whose
  last requests (the previous one, or a retry) the proxy saw may: it
  restarted, it dropped the conversation's track past the 64 it keeps, or
  another client sent them. A request the proxy relayed under another model
  (a plan step, a `/model` switch) counts as seen, unless the proxy has since
  dropped this conversation's track. Anything up to where the proxy first saw
  it may then be cached, for an hour. That span counts as possibly alive for each
  request whose breakpoints reach into it (within 20 positions), and such a
  request may refresh it; once no request has reached it for longer than an
  hour plus 60 s, it is gone. A request out of its reach cannot read it, so the
  span does not keep that request from finding the cache cold. A model whose
  previous request the proxy relayed under another model takes on that model's
  spans that may still live: what they stand for was written before the proxy
  saw the transcript, under either model. The exception
  is a conversation first seen after the proxy has run longer than an hour,
  whose track it never dropped: none of its requests came by in that time, so
  nothing of it may live. This assumes every request of the conversation goes
  through this proxy. Past 16 such spans a conversation's oldest is folded
  into its tracked time and lifetime, and puts it in doubt. The last four
  spans from before it started that were folded away still bound the cut as
  live ones do, and a request that may read one keeps it alive as it would a
  live one. Past those four, any end up to the newest a forgotten one reached
  does, the request's own included: while the proxy is younger than an hour
  plus 60 s, until none could live, and then while a request under another
  fingerprint may have read one.
- **Are all of its tracked entries that may live still held?** An entry
  dropped while it may live (evicted past the 32 a conversation keeps: those
  that surely died go first, then the least recently used of the request's own
  fingerprint that it did not read, then the least recently used, so a side
  question's entries, which the main requests never refresh, are kept while
  the main ones turn over) puts every transcript of the conversation in
  doubt until no tracked entry may live. A transcript in doubt is taken to
  have its previous request cached without the epoch. That is the newest
  request the proxy saw among three: the same request (a retry), one a
  message shorter (when this one appends a message, as a side question
  does), and the turn before. If it saw none of them, the guess is one a
  message shorter, which bounds both of the latter, or, once the conversation
  has forgotten a request it saw (past the 256 it remembers), the request's
  own, which bounds all three. No cut counts on reading that guess, and it is
  never recorded as an entry.

Lifetimes run on a clock that keeps counting while the machine sleeps
(`CLOCK_BOOTTIME` on Linux, `CLOCK_MONOTONIC` on macOS), since the API's
entries expire in real time. Elsewhere the proxy uses the monotonic clock,
which may stop during a suspend, and watches for the wall clock running ahead
of it by more than a second (a suspend, or the clock set forward): after
that, no entry counts as surely alive.

Doubt never makes an epoch look cheaper. An entry counts as surely alive for
the cut only while a request surely wrote or read it within its lifetime minus
60 s, and as possibly alive without the epoch while one may have within its
lifetime plus 60 s. A request surely reads an entry only when it is the newest
within reach and surely alive, and is a tracked entry, not the guess; one it
reads in doubt (say, after a pause on a permission prompt) stays in doubt. A
read refreshes an entry under its own lifetime or the reading breakpoint's
(which one is not documented) and never shortens it: after a sure read it
surely lives the shorter of its own and the longest of the breakpoints that
reach it, unless what it had before lasts longer, and it may live the longest
of them. So an hour-long breakpoint on the first message keeps only the
entries it reaches alive for an hour, not the five-minute ones after it. A
breakpoint on an entry the proxy never saw may have read that entry rather
than written it, so the entry then surely lives only five minutes, whatever
the breakpoint asks for, though it may live an hour (it may have been written
for one, and the read keep it that long); one on an entry it dropped while it
may live, only as long as that entry surely did, though it may live as long as
the dropped one could have, or its own lifetime from that read. The proxy remembers 1,024
entries per conversation dropped while they may live, each until it could no
longer live: a request under its fingerprint with a breakpoint on it or up to
20 messages after it may read it, which keeps it alive as long as its own
lifetime or that breakpoint's. Past that, any entry up to the newest end of
one it forgot under the request's fingerprint counts as possibly one until
none could live (past 256 fingerprints, the oldest count under every
fingerprint), and a request under that fingerprint with a breakpoint up to
20 messages after that end keeps them alive an hour from then; once it folds
a span, any entry at an end the conversation reached. The response settles
it for a request whose last breakpoint is an hour long (and so are the others,
since lifetimes may not grow towards the end): one that reports an hour-long
cache write (`usage.cache_creation.ephemeral_1h_input_tokens`) read no entry
there, which would have served its whole prompt, so it wrote that one, for the
hour. So the first request of a resumed session, whose new prompt may as well
have been a retry of one sent before the proxy started, counts as written once
its response says so. A five-minute write proves nothing: server tools such as
web search add one of their own after their results. Nor does a response
without that breakdown, or one to a request that allows server-side
`fallbacks`, whose usage may be another model's.

Dead content is a candidate at any fullness; old large results only from T% on
(with `--rescue-pct T`), never without a threshold. Two cases skip the cost
test. When the cache is cold (no tracked entry of the conversation may still
live, no span the proxy never saw lies within reach of the request's
breakpoints, and no request under another model or fingerprint may read an
entry of the transcript),
everything is written in full anyway, so no cut costs anything to
rebuild: the cut that removes the most goes, if it removes anything at all. A
request that caches no message (no breakpoint on a message block, nor a
top-level `cache_control`, since a breakpoint on `system` or `tools` alone
caches only those) reads and writes no message entry, so what a cut costs
depends on the transcript's next cached request, which may never come. It
opens an epoch only when the cache is cold (for such a request, no span the
proxy never saw may live at all), or at the ceiling. A client that never
caches a message is cold from its first message on, or an hour after the
proxy first saw it part way through. From
`max(T, min(T + 15, 90))`% full, the threshold plan opens regardless of cost.
Below that, an old large result goes only when eliding it pays, so the window
may fill up to 15 points past T (to 90% at most) before the threshold plan
is forced, plus up to one request's growth, since fullness is the previous
response's: with T = 70 the receipt's session peaks at 86% (172K tokens),
where the threshold trigger alone peaks at 73% (146K). Each epoch's trigger is on its request's `wire.jsonl` record as
`rescue_epoch`: `break_even`, `cold`, `ceiling`, or `threshold` for the plain
threshold trigger.

Token counts are estimates: characters / 4, images at 1,600 tokens whatever
their source, base64 documents at one token per 40 base64 characters (at least
an image's 1,600, about what a PDF page is billed), a document sent by URL or
file id at 1,600 (the proxy cannot see its length), a plain-text document by
its text, an edit's payload by its bytes. Both sides of the
comparison use the same estimate, so its scale cancels.

The tracker also takes two things on trust. Every request is taken to succeed
and write the entries its breakpoints ask for, so one that fails and is never
retried leaves an entry that does not exist. And an entry shorter than the
API's minimum cacheable prompt (1,024 to 4,096 tokens, by model) is counted
like any other. Either can misprice a cut by at most one write of what that
entry would have held.

A block frozen because a later call made it dead remembers that call's id
(`result_evidence_by_id`, `tool_use_evidence_by_id` in `rescue.json`). It is
stubbed only while that call is in the transcript. A conversation rewound to
before the edit (Claude Code's double-Esc) gets the `Read` back verbatim,
not a stub saying it was superseded by an edit it no longer has. Appending
never removes a call, so a growing transcript keeps a byte-identical prefix.
On such a branch the block is live, so it can be frozen again (say, once the
edit is redone, or once it is old and large) under a later entry with its own
note and evidence (`result_alternates_by_id`, `tool_use_alternates_by_id`),
at most four per block. The first entry that holds in a transcript gives the
stub, so a branch still holding the first edit keeps its stub byte for byte.

**What it measured** (the [break-even receipt](../evals/release-delta-break-even-2026-12-07.md):
one synthetic 360-turn session, about 900K raw tokens at the end, no model
called):

- **Dead content alone** (`--rescue-break-even` with no `--rescue-pct`): it goes
  from request 10, where the threshold trigger would wait until the threshold,
  or forever without one. Cache read + write dollars drop 14% against no rescue,
  and 32% with idle gaps. The prompt still reaches 706K tokens.
- **Break-even at 70 against the threshold at 70:**
  - 38% fewer cache dollars under the 20-position lookback (5% under a
    per-message accounting that ignores the lookback); Haiku 5.5 saves 29%.
  - It rewrites the whole conversation 12 times instead of 32.
  - It lets the prompt grow further before the ceiling: 172K peak instead of
    146K, and a 2% larger mean.
- **`--rescue-pct 85` alone** comes within 3% of break-even 70's dollars, with a
  9% larger mean prompt and its first epoch at request 82.
- **Thresholds of 25 and 50** cost 3.1 and 2.2 times as much as no rescue
  under the lookback accounting (break-even with a T of 25, the only low
  threshold measured with it, 2.8 times), while the per-message accounting
  has them saving: keep T at 70 or above.

Its effect on answer quality (a model re-reading a file whose `Read` was stubbed)
is not measured, which is why break-even is opt-in.

**No shortcuts, by construction:**

- *Nothing is destroyed*: every elided `tool_result` (`elided/<sha256>.txt`) and
  elided `tool_use.input` (`elided/<sha256>.json`, plus `store.put_blob` when a
  store is attached) is persisted verbatim **before** the stub exists. Edit
  `tool_use` stubs preserve schema-valid field types and include a bounded
  unified-diff summary (`+N/-M lines`, capped at 320 chars), while superseded
  `Read` stubs note the later edit and exact retrieval handle. (Contrast: the
  rewriting proxy's needle drop left no trace at any price.)
- *Determinism is the cache strategy*: property-tested — same transcript →
  byte-identical rewrite; grown transcript → byte-identical shared prefix.
- *Disclosure everywhere*: `rescued: N` on each wire record, a stderr
  banner on startup ("this mode is not byte-exact"), and the elided files
  themselves as the audit trail. Two more fields appear on a wire record only
  when nonzero (so `wire.jsonl` is byte-identical when nothing happens):
  `rescue_skipped` (blocks left verbatim because their stub would not have
  been smaller than the content) and `store_errors` (the CAS store could not
  be opened or refused a blob; the file-backed stub still resolves, so nothing
  is lost, but the `blob:` handle was not minted).
- *Archive first, verified*: a pre-existing `elided/<sha>.<ext>` is size- and
  hash-checked against its name and rewritten if it is truncated or corrupt,
  so a stub's address always resolves to the right bytes. A block whose
  archive cannot be written goes as it is on that request, and the failure is
  named: `degraded_reason = rescue_archive_write_failed` (one stderr line) plus
  an `archive_errors` count on that request's `wire.jsonl` row. A blob that
  another request put in place meanwhile, with the same bytes (a blob is
  named by its content), counts as written, and a block of an epoch some
  request has already gone out with is tried once more before it goes as it
  is (that request archived it first). The stubs of epochs no request has
  gone out with yet go together or not at all, with either trigger: when one
  of their blocks cannot be archived, none of them goes on that request (sent
  in parts, each part would rebuild the cache again where it starts), and
  they go together with the first request that archives all of them (an id an
  epoch froze again goes with that epoch only where the transcript uses the
  entry that epoch gave it). An epoch loaded from `rescue.json` counts as gone
  out, since the file does not say whether a request went with it before the
  proxy restarted: after a restart during an outage, its blocks go per block.
  Two requests of a transcript in flight together each decide by what has gone
  out when they decide: one that found an epoch not gone out and could not
  archive one of its blocks sends them all as they came, even when the other
  then goes out first with their stubs. A write that works on the second try,
  or a blob found there by then, is no failure: nothing is named or counted.
  Every other block still goes as its stub, so the
  stubs earlier requests sent (archived then) stay byte-identical and the
  request reads the cache its conversation wrote. Break-even tracks that request as it was
  sent, each block as it went, and takes the transcript as one it saw; an
  epoch that request opened and went without (one of its blocks, or of an
  older epoch not gone out, could not be archived) is undone as soon as none
  of its stubs can have gone out (no request whose transcript holds one of
  its ids has been sent with its stubs, or is in flight without having
  taken them out as above) and every later epoch, of any conversation, is
  undone: when that request goes, or when the request that lets go of the
  last hold on it, or that undoes the epoch after it, goes. The next request
  then prices it again at its own transcript; one a request may have gone
  out with stays frozen. Each blob's
  data is fsynced before its rename (up to 8 at a time, when an epoch archives
  several), and then `elided/` gets one best-effort fsync (POSIX only; an
  error there is ignored) before that request's stubs are sent. A blob found
  intact by hashing, which another request may have renamed but not yet
  covered, gets the same directory fsync first. A blob this process has
  already hashed is re-checked by its file identity (device, inode, size,
  mtime, ctime) instead of being re-read, but only once its timestamps are
  older than that check by more than the filesystem's timestamp granularity
  (2 s on whole-second timestamps, else 50 ms), since a same-size rewrite
  within one timestamp tick keeps every field. Until then, as just after an
  epoch, it is hashed on every request, as in 1.3.0. Damage that leaves all of
  those fields unchanged, such as a bad disk sector, is caught only by the
  hash, which then runs once per proxy process. The single writer
  sweeps stale `.*.tmp` files there at startup (an observe-only proxy never
  deletes).
- *Owner-only, not redacted*: the `elided/` directory is kept `0700` (tightened
  once if an older version made it wider; if that chmod fails the proxy
  reports `degraded_reason = elided_dir_permissions`) and blobs written by this
  version are `0600`. They hold the verbatim bytes. Elision does not redact
  secrets; it moves them out of the prompt.
- *Fail-open*: any parse problem forwards the original body untouched.
- *Crash-safe state*: `rescue.json` is fsynced and atomically renamed over the
  previous generation, which stays as `rescue.last_good.json`. A torn or
  invalid `rescue.json` is moved aside to `rescue.json.corrupt` and the backup
  is used (`degraded_reason = rescue_state_recovered`); if both are unusable
  the state starts empty and says `rescue_state_reset`; a failed write says
  `rescue_state_save_failed`. Each is printed to stderr and shown on the
  startup banner. A reset is never silent, because the frozen ids are what
  keep earlier stubs byte-stable.
- *One live writer*: `rescue.lock` is held with `flock` for the proxy's
  lifetime. A second proxy on the same state dir starts observe-only (rescue
  disabled, banner says so) instead of racing the first one's epochs. Where
  `fcntl` is unavailable (Windows) rescue still runs and reports
  `rescue_lock_unavailable`.

**Live validation (real API, threshold forced to 5% so rescue fires on a
cheap session):** a 10-file read-and-report task under active rescue —
5 epochs latched, 5 tool_results elided mid-session, every elided file
intact on disk with its facts, `rescued: 1..5` disclosed on the wire, and
the model finished with **10/10 facts correct**, including facts whose
transcript blocks had been elided. Success under rescue, zero loss.

**Cost in a coding session.** In one capped 60-turn cattrs run, rescue
removed 18 old results and cut cache reads from 2.29M to 2.02M tokens.
Cache writes rose from 57k to 78k. The wrapped session cost $0.48 with rescue
off and $0.49 with it on. Rebuilding the prefix can absorb the savings from
carrying a smaller transcript. Compare runs on task completion as well as
usage. [DeepSWE receipt, iteration 3](../evals/agentbench/deepswe-2026-09-13.md)
