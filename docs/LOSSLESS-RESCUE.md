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
when proxy-observed fullness of the working budget (the context window, at
most 200K tokens by default; see `CTX_WORKING_BUDGET_TOKENS` in
[CONFIGURATION.md](CONFIGURATION.md)) crosses the opt-in threshold, one epoch
freezes a deterministic elision set covering both `tool_result` ordinals (older
than the most recent 6 and larger than 1 KiB, plus superseded pre-edit `Read`
results down to 512 B and resolved failed edit errors) and bulky/superseded edit
`tool_use` inputs (`Write.content`, `Edit`/`MultiEdit`, `replace_file_content`,
`apply_patch`, `ctx_edit`). From then on, every request (the client keeps
resending the full original transcript; it is never aware) is rewritten by the
same pure function to a byte-identical prefix. Further crossings latch further
epochs; sets only grow; state survives restarts (`rescue.json` persists both
`elide` and `elide_tool_use`). For explicit cache-reset handoffs,
`compact_transcript_edits(...)` runs one-shot compaction and
`ctx.checkpoint.create_checkpoint(..., edit_diffs=...)` pins compact diff blobs
against GC.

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
  so a stub's address always resolves to the right bytes. If the archive
  cannot be written, nothing is elided for that request, and the failure is
  named: `degraded_reason = rescue_archive_write_failed` (one stderr line) plus
  an `archive_errors` count on that request's `wire.jsonl` row. Each blob's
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
  startup banner. A reset is never silent, because frozen ordinals are what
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
