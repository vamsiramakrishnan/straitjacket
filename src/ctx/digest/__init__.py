"""Deterministic digest profile registry (SPEC §8, §9).

Detection is deterministic and explainable: profiles are probed in a fixed
order and each detection records why it matched. A profile may decline and
fall back to ``text/v1``.
"""

from __future__ import annotations

import re
import functools
import hashlib
from typing import Any

from importlib import import_module

from ctx import POLICY_VERSION
from ctx.digest.base import DigestContext, Profile, from_intake, result_status
from ctx.execution import focus_hash, update_manifest_digest
from ctx.store import Store
from ctx.textutil import (
    decode_stream,
    neutralize_line_breaks,
    redaction_scope,
    sanitize_for_model,
    short_id,
)
from ctx.workspace import Workspace

# Fixed probe order — (module, class_name, version, has_extract).
# First match wins; text/v1 always matches last.
_PROFILE_SPECS: tuple[tuple[str, str, str, bool], ...] = (
    ("ctx.digest.binprof", "BinaryProfile", "binary/v1", False),  # magic-byte binary before any text profile
    ("ctx.digest.containerprof", "OoxmlProfile", "ooxml/v1", False),  # .docx / .xlsx / .xlsm / .pptx / .odt / .ods / .odp / .epub
    ("ctx.digest.containerprof", "SqliteProfile", "sqlite/v1", False),  # .sqlite / .db read-only schema + row counts
    ("ctx.digest.containerprof", "ArchiveProfile", "archive/v1", False),  # .zip / .whl / .jar / .tar / .tar.gz / .gz safe VFS tree
    ("ctx.digest.pytestprof", "PytestProfile", "pytest/v1", True),
    ("ctx.digest.moreprofs", "GoTestProfile", "gotest/v2", True),
    ("ctx.digest.moreprofs", "CargoTestProfile", "cargotest/v1", True),  # shape-anchored on 'test result:'
    ("ctx.digest.moreprofs", "UnittestProfile", "unittest/v1", True),  # 'Ran N tests' + OK/FAILED
    ("ctx.digest.moreprofs", "JestProfile", "jest/v1", True),
    ("ctx.digest.moreprofs", "GitDiffProfile", "gitdiff/v1", False),
    ("ctx.digest.udiffprof", "UnifiedDiffProfile", "udiff/v1", False),  # intake-only: plain ---/+++/@@ diff
    ("ctx.digest.traceprof", "StackTraceProfile", "trace/v1", False),  # intake-only: trace structure
    ("ctx.digest.lintprof", "LintProfile", "lint/v1", False),  # before Build/LogTemplate
    ("ctx.digest.searchprof", "SearchProfile", "search/v1", False),  # grep/rg file:line:content
    ("ctx.digest.moreprofs", "BuildProfile", "build/v1", False),
    ("ctx.digest.jsonprof", "JsonLinesProfile", "jsonl/v1", False),
    ("ctx.digest.nbprof", "NotebookProfile", "notebook/v1", False),  # BEFORE JsonProfile
    ("ctx.digest.jsonprof", "JsonProfile", "json/v1", False),
    ("ctx.digest.markupprof", "MarkupProfile", "markup/v1", False),  # HTML, SVG, RSS/Atom, XML
    ("ctx.digest.delimprof", "DelimitedDataProfile", "delimited/v1", False),  # CSV/TSV/;/|
    ("ctx.digest.tableprof", "TableProfile", "table/v1", False),  # docker/kubectl aligned tables
    ("ctx.digest.commprof", "CommProfile", "comm/v1", False),  # EML, MBOX, ICS, VCF, SRT/VTT
    ("ctx.digest.logprof", "LogTemplateProfile", "logtemplate/v1", False),
    ("ctx.digest.mdprof", "MarkdownProfile", "markdown/v1", False),
    ("ctx.digest.cfgprof", "ConfigProfile", "config/v1", False),
    ("ctx.digest.intakeprof", "ChunkMapProfile", "chunkmap/v1", False),  # intake-only
    ("ctx.digest.text", "TextProfile", "text/v1", False),
)


class _LazyProfiles:
    """Lazy sequence instantiating each digest profile module only when probed."""

    def __init__(self, specs: tuple[tuple[str, str, str, bool], ...]) -> None:
        self._specs = specs
        self._instances: list[Profile | None] = [None] * len(specs)

    def __len__(self) -> int:
        return len(self._specs)

    def __getitem__(self, index: int) -> Profile:
        n = len(self._specs)
        if index < 0:
            index += n
        if not 0 <= index < n:
            raise IndexError(index)
        inst = self._instances[index]
        if inst is None:
            mod_name, cls_name, _ver, _ext = self._specs[index]
            cls = getattr(import_module(mod_name), cls_name)
            inst = cls()
            self._instances[index] = inst
        return inst

    def __iter__(self):
        for i in range(len(self._specs)):
            yield self[i]

    def __add__(self, other: Any) -> tuple[Profile, ...]:
        if isinstance(other, (tuple, list, _LazyProfiles)):
            return tuple(self) + tuple(other)
        return NotImplemented

    def __radd__(self, other: Any) -> tuple[Profile, ...]:
        if isinstance(other, (tuple, list, _LazyProfiles)):
            return tuple(other) + tuple(self)
        return NotImplemented


_PROFILES: Any = _LazyProfiles(_PROFILE_SPECS)
_DEFAULT_PROFILES = _PROFILES

_CAPPED_INSTANCE: Profile | None = None


def _capped_profile() -> Profile:
    """Lazy loader for CappedProfile (kept out of _PROFILES for extractor_epoch)."""
    global _CAPPED_INSTANCE
    if _CAPPED_INSTANCE is None:
        from ctx.digest.capped import CappedProfile

        _CAPPED_INSTANCE = CappedProfile()
    return _CAPPED_INSTANCE


def detect_profile(ctx: DigestContext) -> tuple[Profile, str]:
    capped = _capped_profile()
    reason = capped.detect(ctx)
    if reason:
        return capped, reason
    for profile in _PROFILES:
        reason = profile.detect(ctx)
        if reason:
            return profile, reason
    return _PROFILES[-1], "fallback"  # pragma: no cover - text always matches


_READ_BANNER_RE = re.compile(r"^Showing lines \d+-\d+ of \d+[ \t]*$")
_READ_FOOTER_RE = re.compile(r"^\.\.\.\s*\[truncated\b.*\]$")
_LINE_NUM_PREFIX_RE = re.compile(r"^[ \t]*(\d+)(: |→|\t)(.*)$")
_UNNUMBER_ADOPT_PROFILES = frozenset({
    "markdown/v1",
    "delimited/v1",
    "json/v1",
    "jsonlines/v1",
    "notebook/v1",
    "markup/v1",
    "config/v1",
    "comm/v1",
    "table/v1",
})


def strip_line_number_wrapper(text: str) -> str | None:
    """Strip uniform sequential line-number prefixes emitted by host file-read
    tools (``1: ...``, ``     1→...``, ``1\\t...``, plus an optional leading
    ``Showing lines A-B of N`` banner) while preserving the exact 1-to-1 line
    count of the stored stream so every line coordinate and minted span stays
    valid against ``ctx get run:<id>#stdout --lines A:B``.

    Returns None when the text is not uniformly line-numbered.
    """
    if not text:
        return None
    raw_lines = text.split("\n")
    has_trailing_nl = bool(raw_lines and raw_lines[-1] == "")
    if has_trailing_nl:
        raw_lines.pop()
    if len(raw_lines) < 10:
        return None

    out: list[str] = []
    start_idx = 0
    if _READ_BANNER_RE.match(raw_lines[0]):
        out.append("")  # preserve exact 1-based blob line indices
        start_idx = 1

    delim: str | None = None
    prev_num: int | None = None
    matched = 0
    non_empty = 0

    for idx in range(start_idx, len(raw_lines)):
        ln = raw_lines[idx]
        if not ln.strip():
            out.append("")
            continue
        if idx == len(raw_lines) - 1 and _READ_FOOTER_RE.match(ln.strip()):
            out.append("")
            continue
        non_empty += 1
        m = _LINE_NUM_PREFIX_RE.match(ln)
        if m:
            num = int(m.group(1))
            d = m.group(2)
            if delim is None:
                delim = d
            if d == delim and (prev_num is None or num == prev_num + 1):
                prev_num = num
                matched += 1
                out.append(m.group(3))
                continue
        out.append(ln)

    if non_empty < 10 or matched * 100 < non_empty * 85:
        return None
    joined = "\n".join(out)
    return joined + "\n" if has_trailing_nl else joined


@functools.lru_cache(maxsize=1)
def extractor_epoch() -> str:
    """Identity of the FACT-tier extraction the registry can currently do.

    Derived from the registry, never hand-maintained. The fact cache keys a
    derived run census on the manifest id alone, and a manifest id does not
    move when this file gains an extractor -- so every store that had already
    derived a unittest / Go / Cargo / Jest run kept serving the old
    pytest-only census after the upgrade that taught those profiles to
    extract, and `ctx q 'fails last'` went on answering "no failures" about a
    run with failures in it. The cached fingerprint carries this epoch beside
    the manifest id, so teaching a profile to extract, or bumping a profile
    version, invalidates exactly the derivations whose answer could change.

    A hand-bumped constant would have the same shape and the same failure:
    the bump is remembered on the day the extractor is written and forgotten
    every day after. Deriving it means the invalidation cannot be forgotten.
    """
    if _PROFILES is _DEFAULT_PROFILES:
        parts = sorted(
            f"{version}:{int(has_extract)}"
            for _mod, _cls, version, has_extract in _PROFILE_SPECS
        )
    else:
        parts = sorted(
            f"{p.version}:{int(type(p).extract is not Profile.extract)}"
            for p in _PROFILES
        )
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]


def is_test_runner_profile(version: object) -> bool:
    """Was a run digested under ``version`` a test runner's run, one whose
    failing tests the fact tier extracts (``facts.derive_run``)? True for
    each registry profile with an extractor (pytest, go test, cargo test,
    unittest, jest), in any of its versions (``pytest/v2`` is pytest's
    failure digest); False for any other profile (``text/v1``: ``exit 3``,
    ``true``, a mistyped command) and for None. Derived from the registry,
    like :func:`extractor_epoch`."""
    if not isinstance(version, str) or "/" not in version:
        return False
    if _PROFILES is _DEFAULT_PROFILES:
        names = {v.split("/")[0] for _mod, _cls, v, has_extract in _PROFILE_SPECS if has_extract}
    else:
        names = {p.version.split("/")[0] for p in _PROFILES if type(p).extract is not Profile.extract}
    return version.split("/")[0] in names


# Lines a profile emits that are pure bookkeeping: provenance, byte counts, and
# accounting about what it chose to omit. Anything NOT matching is evidence the
# profile derived — a failure census, a span, a schema, a heavy-hitter table —
# and evidence is worth its bytes however small the output was.
_ACCOUNTING_LINE = re.compile(
    r"""^\s*(
        cwd: | command: | exit[: ] | signal[: ] | timed\ out
      | stdout: | stderr: | summary: | coverage:
      | parsed: | shown: | tests: | omitted
      | next: | ctx\             # retrieval affordances, not findings
      | ---\ stderr\ ---
    )""",
    re.VERBOSE,
)


def _only_accounting(body: str) -> bool:
    """True when the profile added no evidence — only bookkeeping."""
    for line in body.splitlines():
        if line.strip() and not _ACCOUNTING_LINE.match(line):
            return False
    return True


def _pass_through_if_digest_earned_nothing(ctx: Any, body: str, ws: Workspace) -> str:
    """Emit the output plainly when the digest around it earned no bytes.

    A profile's scaffolding pays for itself on a flood and not at all on two
    lines. Measured: a passing 98-byte pytest run rendered a 248-byte digest
    (2.5x) whose `coverage:` block spent five lines accounting for the omission
    of one line out of two — and the actual result line ("1 passed") was the
    thing omitted. Replaying this repo's own sessions showed short ones coming
    out worse under the harness than without it.

    The test is *evidence*, not size. An earlier attempt compared byte counts
    and suppressed pytest failure spans and JSON schema summaries, which are
    worth far more than their length. So pass through only when every line the
    profile produced is bookkeeping (:data:`_ACCOUNTING_LINE`) — any derived
    finding blocks it — and only when the whole output fits inline anyway. The
    run handle still addresses the stored capture, so nothing becomes
    unretrievable. Fail-open: any problem keeps the profile's rendering."""
    try:
        content = sum(v.bytes for v in (ctx.stdout, ctx.stderr) if v.bytes)
        if ctx.manifest["result"].get("outputIncomplete"):
            return body  # never relabel a head with its tail lost as complete
        if not content or content > ws.config.budgets.max_inline_bytes:
            return body  # large enough that the digest is doing real work
        intake = from_intake(ctx)
        checked = body
        if intake:
            # The intake provenance line is bookkeeping too (intake digests
            # carry it instead of cwd/command/exit).
            checked = "\n".join(
                ln for ln in body.splitlines() if not ln.startswith("intake: ")
            )
        if not _only_accounting(checked):
            return body  # the profile found something; keep it
        if intake:
            status = ctx.intake_line(sizes=False)
        else:
            r = ctx.manifest["result"]
            status = result_status(r)
        out = [f"{status} · output (complete):"]
        for view in (ctx.stdout, ctx.stderr):
            if view.bytes:
                if view is ctx.stderr and ctx.stdout.bytes:
                    out.append("--- stderr ---")
                out.extend(view.text_lines)
        plain = "\n".join(out)
        return plain if len(plain.encode("utf-8")) < len(body.encode("utf-8")) else body
    except Exception:
        return body


_PEM_GRAM = 6


def _blank_private_key_fragments(ctx: Any, body: str) -> str:
    """Blank, at the same width, any text in ``body`` copied from inside a
    private-key block of the captured streams.

    A profile shows single lines -- a log template, an exceptional line, a
    table cell, a diagnostic -- and a key's body lines carry nothing a
    pattern can match without the BEGIN line, which is usually not among
    them. So the blocks are located in the stream (plain ``str.find``,
    linear; :func:`ctx.textutil.pem_spans`) and every run of the body that
    is covered by a 6-character window of a block's content is blanked --
    which also catches a line the profile transformed (digits masked to
    ``<*>``) or clipped. Identity when the streams hold no private key or
    the policy excludes the pattern.
    """
    from ctx.textutil import active_patterns, pem_spans

    if "private-key" not in {n for n, _ in active_patterns()}:
        return body
    grams: set[str] = set()
    for view in (ctx.stdout, ctx.stderr):
        text = view.text
        if "PRIVATE KEY-----" not in text:
            continue
        for a, b in pem_spans(text):
            for ln in text[a:b].split("\n"):
                ln = ln.strip()
                if ln.startswith("-----") or len(ln) < _PEM_GRAM:
                    continue
                grams.update(ln[i:i + _PEM_GRAM] for i in range(len(ln) - _PEM_GRAM + 1))
    if not grams:
        return body
    cover = bytearray(len(body))
    for i in range(len(body) - _PEM_GRAM + 1):
        if body[i:i + _PEM_GRAM] in grams:
            cover[i:i + _PEM_GRAM] = b"\x01" * _PEM_GRAM
    if not any(cover):
        return body
    return "".join("*" if c and ch != "\n" else ch for ch, c in zip(body, cover))


def render_run_digest(
    store: Store,
    ws: Workspace,
    manifest: dict[str, Any],
    *,
    focus: str | None = None,
    op: str = "run",
    dense: bool = False,
    plan: Any = None,
    contained: bool = True,
    producer: str | None = None,
    record_delivery: bool = True,
    picker: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Produce the bounded deterministic digest for a captured invocation and
    republish the manifest with its final digest identity.

    ``op`` names the verb for telemetry attribution only (`ctx gain` by-verb
    rows); it never participates in digest bytes or content identity.

    ``dense`` is the reflex arc's densify-on-starvation switch (docs/REFLEX.md
    layer 3): profiles may render the full census instead of first-failure
    detail. The flag itself is never written into digest meta — identity
    remains a pure function of the rendered bytes, and the caller declares
    the densified rendering in the *printed* header only.

    ``plan`` is the resolver's DeliveryPlan (docs/EDC.md §5.4), duck-typed —
    the caller (cli) resolves it once and hands it through; profiles that
    honor plans (pytest/v2) obey its mode/budget knobs, others ignore it.
    Like ``dense``, the plan selects among deterministic renderings; digest
    identity remains a pure function of the rendered bytes.

    ``picker`` marks a live delivery (``ctx run``, the hook's output gate):
    only there may ``[picker] mode = shadow|model`` consult the decision
    endpoint for the evidence map. Every other caller (replay, jobs, plans,
    intake) renders the local map, so re-digesting never sends anything.

    Returns (digest_text, final_manifest).
    """
    ctx = DigestContext.load(store, ws, manifest, focus=focus)
    ctx.dense = bool(dense)
    ctx.plan = plan
    run = _picker_run(ws, ctx, focus) if picker else None
    ctx.picker = run
    profile, reason = detect_profile(ctx)

    # Host file-read tools often prepend sequential line numbers (`1: `, `1→`)
    # and a `Showing lines A-B of N` banner. When detection fell through to
    # `text/v1`, re-sniff with uniform line prefixes stripped while keeping the
    # exact 1-to-1 line count so every minted span addresses the stored blob.
    if profile.version == "text/v1" and not from_intake(ctx) and ctx.stdout.text:
        cleaned = strip_line_number_wrapper(ctx.stdout.text)
        if cleaned is not None:
            from ctx.digest.base import StreamView

            clean_view = StreamView(
                name=ctx.stdout.name,
                bytes=ctx.stdout.bytes,
                lines=ctx.stdout.lines,
                media_type=ctx.stdout.media_type,
                text=cleaned,
                parsed_fully=ctx.stdout.parsed_fully,
                head=cleaned[:64].encode("utf-8", "replace"),
            )
            alt_ctx = DigestContext(
                ws=ctx.ws,
                manifest=ctx.manifest,
                stdout=clean_view,
                stderr=ctx.stderr,
                focus_terms=ctx.focus_terms,
                store=ctx.store,
                suggestion_cap=ctx.suggestion_cap,
                dense=ctx.dense,
                plan=ctx.plan,
                picker=ctx.picker,
            )
            alt_profile, alt_reason = detect_profile(alt_ctx)
            if alt_profile.version in _UNNUMBER_ADOPT_PROFILES:
                ctx = alt_ctx
                profile, reason = alt_profile, alt_reason

    # Resolve automatic hints for text and structured exploration profiles.
    # Explicit focus (including "") always wins and disables auto-focus.
    if focus is None and profile.version in ("text/v1", "search/v1", "json/v1", "jsonl/v1"):
        from ctx.task_context import current_focus_context

        focus = current_focus_context(ws.root)
        if focus:
            focused = DigestContext.load(store, ws, manifest, focus=focus)
            focused.dense, focused.plan = ctx.dense, ctx.plan
            focused.picker = _picker_run(ws, focused, focus) if picker else None
            ctx = focused
            if focused.picker is not None:
                run = focused.picker

    # Clip helpers (textutil.clip_redacting) honour the workspace policy:
    # redaction off means no clip is ever blanked.
    with redaction_scope(ws.config.redaction):
        body = profile.render(ctx)
    body = _pass_through_if_digest_earned_nothing(ctx, body, ws)
    # Payload text inside the body may carry a line break other than \n
    # (a lone \r, U+0085, U+2028, U+2029); render it visibly so content can
    # never start a digest line. Identity for bodies without one.
    body = neutralize_line_breaks(body)
    with redaction_scope(ws.config.redaction):
        body = _blank_private_key_fragments(ctx, body)
    body, redactions = sanitize_for_model(body, ws.config.redaction)
    if ctx.evmap_fired:
        # The evidence map replaced these before cutting its lines.
        from ctx.textutil import shown_marker_names

        redactions = sorted(set(redactions) | set(shown_marker_names(body, ctx.evmap_fired)))
    if redactions:
        body += "\nredaction: applied [" + ", ".join(redactions) + "]"

    # Per-outcome profile versioning (EDC phase 3): a profile may declare
    # the version of the rendering it actually produced (pytest/v2 for
    # failure evidence, pytest/v1 for the byte-identical pass path).
    profile_version = ctx.meta_profile_version or profile.version

    digest_meta = {
        "profile": profile_version,
        "policy": POLICY_VERSION,
        "focusHash": focus_hash(focus),
        "bytesHash": "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest(),
    }
    if run is not None and run.model_used:
        # The bytes already differ from the local rendering's; this names
        # the recorded scores that chose them, so the run identity says the
        # digest was model-picked and two scorings never share an id.
        digest_meta["picker"] = f"model:{run.scores_hash}"
    final_id, final_manifest = update_manifest_digest(store, manifest, digest_meta)
    short = short_id(final_id)
    if run is not None:
        run.finish(f"run:{short}")

    header = f"[ctx run:{short} profile={profile_version}]"
    digest = header + "\n" + body.replace("run:PENDING", f"run:{short}")

    from ctx.retrieval import record_telemetry

    raw = sum(int(s["bytes"]) for s in manifest["streams"].values())
    # `contained=False` means the host had no way to substitute this digest for
    # the raw result, so the raw bytes reached the transcript anyway. The
    # artifact is still stored and addressable, but claiming the digest's size
    # as "emitted" would book a saving that never happened — so the event is
    # recorded at raw->raw, a real event with an honest zero gain.
    emitted = len(digest.encode("utf-8")) if contained else raw
    if record_delivery:
        record_telemetry(store, op, raw, emitted)

    # Graduated engagement (mechanism C): an output too large to inline is
    # the measured proof the task outgrew "small" — graduate the session.
    if raw > ws.config.budgets.result_tokens * 3 and ws.config.engagement.mode == "auto":
        from ctx.engagement import note_truncation

        note_truncation(ws.root)

    _announce_expensive_capture(
        ws, op, short, raw, len(digest.encode("utf-8")), producer
    )
    return digest, final_manifest


def _picker_run(ws: Workspace, ctx: DigestContext, focus: str | None):
    """A :class:`ctx.digest.picker.PickerRun` for a live delivery. In the
    default local mode it only records the local choice (the baseline of
    ``ctx replay --picker``); nothing is sent and no client is imported."""
    policy = getattr(ws.config, "picker", None)
    if policy is None:
        return None
    try:
        from ctx.digest.picker import PickerRun

        return PickerRun(policy, ws.root, ctx.command_line(), focus)
    except Exception:
        return None


#: Only a capture that actually cost something is worth telling a peer about.
#: A three-line `git status` announced to another harness is noise; a 40k-token
#: test flood that has already been contained is evidence the peer would
#: otherwise pay to reproduce.
_ANNOUNCE_MIN_RAW_BYTES = 32_768


def _announce_expensive_capture(
    ws: Workspace, op: str, short: str, raw: int, emitted: int,
    producer: str | None = None,
) -> None:
    """Publish an expensive capture's *address* to the cross-harness relay.

    The store is already workspace-scoped and content-addressed, so a digest
    produced under one harness has always been resolvable from another. What
    was missing is that the other harness had no way to *know*. This closes
    that: the second harness learns the address at its next hook boundary and
    resolves it under its own permissions, instead of re-running the build to
    rediscover the same bytes.

    Gated three ways, in cost order: the raw capture must be large enough to
    be worth a peer's attention, the relay queue file must exist at all, and
    somebody must actually be watching the ``digest`` topic. A workspace with
    no relay pays one ``os.path.exists`` per capture. Never raises — an
    unannounced digest is still a perfectly good digest.
    """
    if raw < _ANNOUNCE_MIN_RAW_BYTES:
        return
    try:
        import os

        from ctx.sessiondir import session_reads_dir

        if not os.path.exists(session_reads_dir(ws.root, "relay", "relay.jsonl")):
            return
        from ctx import relay

        # `producer` names the harness whose tool call produced this capture,
        # threaded down from the hook, so the fan-out can skip it: being told
        # about your own output is noise dressed as collaboration. Threaded
        # rather than stashed in the environment or a module global — the
        # hook normally runs in a fresh interpreter, but tests and embedders
        # call it in-process, where either of those would leak one call's
        # identity into every later capture.
        relay.publish(
            ws.root,
            topic="digest",
            selector=op,
            ref=f"run:{short}#stdout",
            origin="ctx-capture",
            note=f"{op}: {raw // 1024} KiB captured, {emitted // 4} tok digest",
            exclude=producer,
        )
    except Exception:  # noqa: BLE001 — advisory, never part of the capture path
        pass


def synthesize_manifest(
    store: Store,
    ws: Workspace,
    tool_name: str,
    stdout: str,
    stderr: str = "",
    *,
    is_error: bool = False,
    argv: list[str] | None = None,
) -> dict[str, Any]:
    """Store ``stdout``/``stderr`` as blobs and build the pending
    ``ctx.invocation/v1`` manifest :func:`digest_output` digests.

    Split out of :func:`digest_output` unchanged so a caller that needs the
    render without the emission-boundary filtering (``ctx.intake``, whose
    digest must not depend on session engagement state) shares the one
    manifest synthesis instead of keeping a copy of it.
    """
    out_b = stdout.encode("utf-8")
    err_b = stderr.encode("utf-8")
    out_hash = store.put_blob(out_b)
    err_hash = store.put_blob(err_b)

    def _stream(blob_hash: str, data: bytes) -> dict[str, Any]:
        size = len(data)
        _, encoding, media_type = decode_stream(data[:8192] if size else b"")
        lines = data.count(b"\n") + (0 if (not data or data.endswith(b"\n")) else 1)
        return {
            "blob": f"sha256:{blob_hash}",
            "bytes": size,
            "lines": lines,
            "mediaType": media_type if size else "text/plain",
            "encoding": encoding if size else "utf-8",
        }

    manifest: dict[str, Any] = {
        "schema": "ctx.invocation/v1",
        "workspaceId": ws.workspace_id,
        "cwd": ".",
        "argv": list(argv) if argv else [tool_name],
        "shell": False,
        # A tool result the host flagged as an error is recorded as one. This
        # was a constant 0: `is_error` only scaled the budget, so the digest
        # header for a failed build's stack trace read "exit 0" and the stored
        # manifest remembered a success. The host's flag is the only exit
        # status a tool result has; 1 is the conventional non-zero.
        "result": {"exitCode": 1 if is_error else 0, "signal": None, "timedOut": False},
        "streams": {
            "stdout": _stream(out_hash, out_b),
            "stderr": _stream(err_hash, err_b),
        },
        # Source nulled: the identity of a hook-captured result is a pure
        # function of (bytes, tool_name, is_error), so the same payload always
        # mints the same run id — no git head / worktree hash / timestamps.
        "source": {"gitHead": None, "worktreeHash": None},
        "digest": {
            "profile": "text/v1",
            "policy": POLICY_VERSION,
            "focusHash": focus_hash(None),
            "bytesHash": "sha256:" + "0" * 64,
        },
    }
    return manifest


def digest_output(
    store: Store,
    ws: Workspace,
    tool_name: str,
    stdout: str,
    stderr: str = "",
    *,
    is_error: bool = False,
    argv: list[str] | None = None,
    contained: bool = True,
    producer: str | None = None,
    picker: bool = False,
    focus: str | None = None,
) -> tuple[str, str]:
    """Digest an already-produced tool result (not a shell capture).

    ``contained`` is False when the calling host has no output-substitution
    field, so this digest is stored and addressable but never replaces the raw
    result in the transcript. It only affects telemetry honesty (see
    :func:`render_run_digest`), never the digest bytes.

    The universal emission gate (``ctx.hook._emission_gate``) calls this when a
    PostToolUse tool result exceeds the byte budget: it persists the raw bytes
    losslessly, synthesizes a ``ctx.invocation/v1`` manifest, and reuses
    :func:`render_run_digest` to produce a bounded digest carrying a working
    ``ctx get run:<short>#stdout`` retrieval ref.

    By default the manifest ``argv`` is ``[tool_name]`` only — never the
    tool's arguments — so the command-anchored profiles (git-diff, pytest,
    search, build) decline and the result is classified purely on its
    *shape*. That is the if-ladder cure: a new tool needs no new code
    because dispatch is by output shape. A caller that *knows* the true
    command (session replay reconstructing a steered `ctx run`) may pass
    ``argv`` explicitly to restore command-anchored detection; identity is
    then a pure function of (bytes, argv).

    Returns ``(bounded_digest_text, short_run_id)``.
    """
    manifest = synthesize_manifest(
        store, ws, tool_name, stdout, stderr, is_error=is_error, argv=argv
    )

    digest, final = render_run_digest(store, ws, manifest, focus=focus,
                                      contained=contained, producer=producer,
                                      picker=picker)
    short = short_id(final.get("id", ""))

    from ctx.engagement import filter_digest, suggestion_cap
    from ctx.textutil import bounded

    budget = (
        ws.config.budgets.result_tokens
        if "output (complete):" in digest
        else ws.config.budgets.digest_tokens
    )
    from ctx.digest.evidence_map import budget_tokens, deliver

    extra = budget_tokens(ws, digest)
    if extra:
        # digest_tokens plus exactly the map's bytes, failure or not.
        budget += extra
    elif is_error:
        budget = int(budget * ws.config.budgets.failure_budget_factor)
    eng = ws.config.engagement
    cap = suggestion_cap(ws.root, mode=eng.mode, lean_models=eng.lean_models)
    return deliver(filter_digest(digest, cap), budget), short
