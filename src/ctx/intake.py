"""Intake: artifactize content ctx does not govern, once, at first entry.

Everything else enters the store as the output of a command ctx ran or a
tool result a hook caught. A pasted 3 MB log, a JSON dump or a long document
reached the conversation with no such door, so it flooded the window. Intake
is that door: raw bytes in, a bounded digest and a retrieval handle out.

* **Text** goes through the existing digest machinery
  (:func:`ctx.digest.synthesize_manifest` + :func:`ctx.digest.render_run_digest`),
  never a second digester. Shape profiles (JSON, logs, …) apply as they do to
  tool output; a large payload none of them claims gets the intake-only
  ``chunkmap/v1`` table instead of a head/tail window. The manifest is
  stamped with :data:`ctx.digest.base.INTAKE_TOOL` so profiles can tell
  intake from command output with :func:`ctx.digest.base.from_intake`.
* **Binary** goes to the store as a leased blob and is described by
  :func:`describe_binary` -- the ONE seam a media package replaces.
* **Identity** is a pure function of (bytes, label, name): the same payload
  under the same label mints the same handle and byte-identical digest bytes.
  The session's task query never steers it (focus is explicit or empty) and
  the engagement filter that trims ``next:`` lines for passive sessions is
  not applied: the handle and its continuations are the whole point of an
  intake, and a filter that depends on session state would break identity.
* **A digest pays for itself**: a payload smaller than the scaffolding that
  would wrap it is delivered verbatim (still redacted, still stored and
  addressable through the receipt).

Nothing here calls a model.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ctx.digest.base import INTAKE_TOOL
from ctx.store import Store
from ctx.textutil import (
    bounded,
    encode_exact,
    estimate_tokens,
    fmt_bytes,
    fmt_int,
    neutralize_line_breaks,
    one_line,
    sanitize_for_model,
    short_id,
)
from ctx.workspace import Workspace

INTAKE_SCHEMA = "ctx.intake/v1"
#: Lease reason on everything intake stores. Distinct from ``retention`` so
#: an explicit ``ctx gc --retention-days N`` (which overrides the default
#: retention leases) does not collect a payload the user handed over on
#: purpose; it still expires after the configured retention window.
LEASE_REASON = "intake"

_SAFE_RE = re.compile(r"[^A-Za-z0-9._+-]+")
_LABEL_CHARS = 48


from ctx import CtxError


class IntakeError(CtxError):
    """A declared refusal: nothing was stored. The message says why."""


class ClipboardUnavailable(IntakeError):
    """No clipboard tool is installed, or every one that is failed."""


def _safe_token(value: str | None, default: str | None) -> str | None:
    """Labels and names ride in argv and in model-visible text, so they are
    reduced to a shell- and profile-inert alphabet: no whitespace, slash,
    ``=`` or quote, which also keeps argv-anchored profiles (pytest, grep,
    cargo…) from mistaking a label for a command."""
    if value is None:
        return default
    token = _SAFE_RE.sub("_", value).strip("._")[:_LABEL_CHARS]
    return token or default


@dataclass(frozen=True)
class IntakeReceipt:
    kind: str                 # "text", or a binfmt format (png, pdf, zip, binary, …)
    address: str              # run:<short>#stdout for text, blob:<short> for binary
    label: str
    name: str | None
    bytes: int
    lines: int | None         # None for binary
    raw_tokens: int           # estimated tokens if the payload were inlined raw
    delivered_tokens: int     # estimated tokens of ``digest``
    profile: str              # digest profile that rendered it
    digest: str               # the bounded, redacted, model-visible text
    passthrough: bool = False  # True when ``digest`` is the payload itself
    lossy: bool = False       # True when invalid UTF-8 was replaced before storing
    encoding: str = "utf-8"   # source text encoding; stored as UTF-8 either way

    def to_json(self) -> dict[str, Any]:
        return {
            "schema": INTAKE_SCHEMA,
            "kind": self.kind,
            "address": self.address,
            "label": self.label,
            "name": self.name,
            "bytes": self.bytes,
            "lines": self.lines,
            "tokens": {"raw": self.raw_tokens, "delivered": self.delivered_tokens},
            "profile": self.profile,
            "passthrough": self.passthrough,
            "lossy": self.lossy,
            "encoding": self.encoding,
            "digest": self.digest,
        }


# ------------------------------------------------------------- classification
_UTF16_BOMS = ((b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"))


def _utf16_text(data: bytes) -> tuple[str, str] | None:
    """(text, encoding) for byte-order-marked UTF-16 that decodes strictly --
    what Windows tools and PowerShell redirection write -- else None. Its NUL
    bytes would otherwise make it look binary."""
    for bom, encoding in _UTF16_BOMS:
        if data.startswith(bom) and len(data) % 2 == 0:
            try:
                return data[len(bom):].decode(encoding), encoding
            except UnicodeDecodeError:
                return None
    return None


def binary_kind(data: bytes) -> str | None:
    """The binfmt format of a binary payload, or None for text.

    Magic bytes decide, except for BMP's two-byte ``BM`` magic, which plain
    text ("BMW…") starts with too: that is binary only if it also fails the
    text test. A NUL in the first 8 KiB (the window ``decode_stream`` uses)
    is binary of unknown format.
    """
    from ctx import binfmt

    if _utf16_text(data) is not None:
        return None
    fmt = binfmt.sniff_format(data[:1024])
    has_nul = b"\x00" in data[:8192]
    if fmt == "text":
        return "binary" if has_nul else None
    if fmt == "svg" and not has_nul:
        # SVG is UTF-8 XML text (matching binprof: "SVG stays text"), so it
        # routes to markup/v1 with viewBox + <text> labels + line ranges.
        return None
    if fmt == "bmp" and not has_nul:
        try:
            data.decode("utf-8")
            return None
        except UnicodeDecodeError:
            pass
    return fmt


# ------------------------------------------------------------------ the seam
_BOX_SCAN = 256          # boxes walked per level of an ISO-BMFF file
_VIDEO_KINDS = {"mp4": "video", "mov": "video", "mkv": "video", "webm": "video",
                "avi": "video", "m4a": "audio", "mp3": "audio", "wav": "audio",
                "flac": "audio", "ogg": "audio"}


def _boxes(data: bytes, start: int, end: int):
    """(type, body_start, body_end) of the ISO-BMFF boxes in [start, end),
    bounded in count and never past ``end`` (an untrusted size ends the walk)."""
    at, seen = start, 0
    while at + 8 <= end and seen < _BOX_SCAN:
        size = int.from_bytes(data[at:at + 4], "big")
        kind = data[at + 4:at + 8]
        head = 8
        if size == 1 and at + 16 <= end:
            size, head = int.from_bytes(data[at + 8:at + 16], "big"), 16
        elif size == 0:
            size = end - at
        if size < head or at + size > end:
            return
        yield kind, at + head, at + size
        at += size
        seen += 1


def _isobmff_facts(data: bytes) -> tuple[float | None, tuple[int, int] | None]:
    """Duration (``mvhd``) and the first visual track size (``tkhd``) of an
    MP4/MOV, stdlib only and bounded; (None, None) whatever goes wrong. The
    facts are from an untrusted header: shown as such, never acted on."""
    duration, size = None, None
    try:
        for kind, a, b in _boxes(data, 0, len(data)):
            if kind != b"moov":
                continue
            for sub, sa, sb in _boxes(data, a, b):
                if sub == b"mvhd" and sb - sa >= 32:
                    v1 = data[sa] == 1
                    scale = int.from_bytes(data[sa + (20 if v1 else 12):sa + (24 if v1 else 16)], "big")
                    dur = int.from_bytes(data[sa + (24 if v1 else 16):sa + (32 if v1 else 20)], "big")
                    if scale > 0 and 0 < dur / scale < 7 * 86400:
                        duration = round(dur / scale, 3)
                elif sub == b"trak" and size is None:
                    for tk, ta, tb in _boxes(data, sa, sb):
                        if tk == b"tkhd" and tb - ta >= 84:
                            off = ta + (88 if data[ta] == 1 else 76)
                            w = int.from_bytes(data[off:off + 4], "big") >> 16
                            h = int.from_bytes(data[off + 4:off + 8], "big") >> 16
                            if 0 < w <= 16384 and 0 < h <= 16384:
                                size = (w, h)
            break
    except (IndexError, ValueError):
        return None, None
    return duration, size


def _media_lines(info: Any, data: bytes, address: str) -> list[str]:
    """What an intaken image or video is, what it would cost, and the exact
    ``ctx view`` commands, from header bytes only (no Pillow, no ffmpeg), so
    intake never depends on the optional engines and the digest stays a pure
    function of the bytes. Token figures are the project's estimates."""
    from ctx import binfmt, mediaread

    fmt = info.format
    q = address
    if fmt in ("png", "jpeg", "gif", "webp", "bmp", "tiff") and info.width and info.height:
        w, h = int(info.width), int(info.height)
        if not (0 < w <= 65535 and 0 < h <= 65535):
            return []
        rows, cols = mediaread.default_grid(w, h)
        cell = f"{chr(ord('A') + min(2, cols) - 1)}{min(2, rows)}"
        lo, hi, basis = mediaread.image_cost(w, h, model="")
        out = [f"media: image {w}×{h} · {mediaread.fmt_cost(lo, hi)} tok if shown "
               f"whole (estimate; {basis})"]
        out.append(f"next: ctx view {q}  (overview with a labelled {rows}x{cols} grid)")
        out.append(f"next: ctx view {q} --grid {rows}x{cols} --cell {cell}  (one cell "
                   "from the original pixels, {} tok est.)".format(
                       mediaread.fmt_cost(*mediaread.cell_cost(w, h, rows, cols, model="")[:2])))
        return out
    kind = _VIDEO_KINDS.get(fmt)
    if kind is None or fmt not in binfmt.MEDIA_FORMATS | {"ogg"}:
        return []
    duration, size = _isobmff_facts(data) if fmt in ("mp4", "mov", "m4a") else (None, None)
    facts = [f"media: {kind} {fmt}"]
    if size and kind == "video":
        facts.append(f"{size[0]}×{size[1]}")
    if duration is not None:
        whole = int(duration)
        facts.append(f"{whole // 60}:{whole % 60:02d} (header)")
        if size and kind == "video":
            plo, phi, pbasis = mediaread.image_cost(*size, model="")
            import math

            # duration > 0 here (checked when parsed), so ceil() is at least 1:
            # the same one-frame-per-started-second basis as ctx.media.raw_tokens.
            n = math.ceil(duration)
            facts.append(f"{mediaread.fmt_cost(plo * n, phi * n)} tok at one frame per "
                         f"second (estimate; {pbasis})")
    else:
        facts.append("duration: from `ctx view` (needs ffprobe)")
    out = [" · ".join(facts)]
    if kind == "audio":
        out.append(f"next: ctx view {q}  (duration and codecs; audio is never transcribed)")
        return out
    out.append(f"next: ctx view {q}  (contact sheet of timestamped frames; needs ffmpeg)")
    mid = f"{duration / 2:.1f}".rstrip("0").rstrip(".") if duration else "1"
    out.append(f"next: ctx view {q} --at {mid}  (one frame, seconds or m:ss)")
    return out


def describe_binary(
    store: Store, ws: Workspace, data: bytes, *, kind: str, label: str, name: str | None
) -> IntakeReceipt:
    """Store a binary payload under a lease and describe it.

    THE SEAM for media: a later package replaces this body (image/video
    handling) and nothing else in intake needs to change. Contract it must
    keep: the bytes are stored losslessly and leased (:data:`LEASE_REASON`),
    the digest is deterministic, bounded by ``digest_tokens`` and sanitized,
    and the address resolves through ``ctx get``.
    """
    from ctx import binfmt, containers

    blob = store.put_blob(data)
    store.lease(blob, LEASE_REASON, ttl_days=store.retention_days)
    address = f"blob:{short_id(blob)}"
    refined = containers.sniff_container(data)
    cinfo = containers.inspect_container(data, refined) if refined else None
    cprof = containers.profile_for_format(refined) if (refined and cinfo and not cinfo.get("error")) else None
    if cprof is not None and cinfo is not None:
        header = [
            f"[ctx {address} profile={cprof}]",
            f"intake: {label}" + (f" · {name}" if name else ""),
        ]
        body_lines, sugg, notes = containers.render_container_body(
            cinfo, address=address, policy=ws.config.redaction, header=header, level=0
        )
        for cmd in sugg[:3]:
            body_lines.append(f"next: {cmd}")
        body_lines.extend(notes)
        text, redactions = sanitize_for_model("\n".join(body_lines), ws.config.redaction)
        if redactions and "redaction: applied [" not in text:
            text += "\nredaction: applied [" + ", ".join(redactions) + "]"
        text = bounded(
            text,
            ws.config.budgets.digest_tokens,
            truncation_continuation=f"ctx get {address} --bytes 1:64",
        )
        return IntakeReceipt(
            kind=refined or kind,
            address=address,
            label=label,
            name=name,
            bytes=len(data),
            lines=None,
            raw_tokens=estimate_tokens(len(data)),
            delivered_tokens=estimate_tokens(len(encode_exact(text))),
            profile=cprof,
            digest=text,
        )

    header = f"[ctx {address} profile=binary/v1]"
    lines = [header, f"intake: {label}" + (f" · {name}" if name else "")]
    info = binfmt.inspect(data)
    if "pdf_version" in info.extra:  # decoded header bytes: payload text
        info.extra["pdf_version"] = one_line(str(info.extra["pdf_version"]))
    lines.append(binfmt.render_digest(info, address=address))
    lines.extend(_media_lines(info, data, address))
    text, redactions = sanitize_for_model("\n".join(lines), ws.config.redaction)
    if redactions:
        text += "\nredaction: applied [" + ", ".join(redactions) + "]"
    text = bounded(text, ws.config.budgets.digest_tokens,
                   truncation_continuation=f"ctx get {address} --bytes 1:64")
    return IntakeReceipt(
        kind=kind, address=address, label=label, name=name, bytes=len(data),
        lines=None, raw_tokens=estimate_tokens(len(data)),
        delivered_tokens=estimate_tokens(len(encode_exact(text))),
        profile="binary/v1", digest=text,
    )


# ------------------------------------------------------------------- intake
def intake_bytes(
    store: Store,
    ws: Workspace,
    data: bytes,
    *,
    label: str = "paste",
    name: str | None = None,
    focus: str | None = None,
    record_delivery: bool = True,
) -> IntakeReceipt:
    """Store ``data`` and return its receipt (bounded digest + handle).

    ``record_delivery=False`` skips the delivery telemetry event (forwarded to
    ``render_run_digest``): for a caller, such as the prompt gate, that cannot
    claim the bytes were kept out of the context and books its own event."""
    if not data:
        raise IntakeError("nothing to intake: the payload is empty")
    # Redact BEFORE the token is clipped to its display width, so a clip can
    # never leave a fragment of a credential that only matches whole.
    policy = ws.config.redaction
    # Bounded first (the token keeps 48 characters; 4 KiB of context is
    # plenty to recognize a secret straddling that cut) so a hostile argument
    # cannot make the patterns run long.
    label = _safe_token(sanitize_for_model(label[:4096], policy)[0] if label else label, "paste") or "paste"
    name = _safe_token(sanitize_for_model(Path(name).name[:4096], policy)[0] if name else None, None)

    kind = binary_kind(data)
    if kind is not None:
        return describe_binary(store, ws, data, kind=kind, label=label, name=name)

    from ctx.digest import render_run_digest, synthesize_manifest

    encoding = "utf-8"
    utf16 = _utf16_text(data)
    if utf16 is not None:
        # Stored as its UTF-8 transcoding (the store's text form); the
        # source encoding is part of identity and named in the digest.
        (text, encoding), lossy = utf16, False
    else:
        try:
            text, lossy = data.decode("utf-8"), False
        except UnicodeDecodeError:
            # The digest machinery stores text; a lossy view is declared,
            # never silent. The receipt says so; the stored blob is that view.
            text, lossy = data.decode("utf-8", "replace"), True

    argv = [INTAKE_TOOL, f"label:{label}"] + ([f"name:{name}"] if name else [])
    if encoding != "utf-8":
        argv.append(f"encoding:{encoding}")
    manifest = synthesize_manifest(store, ws, INTAKE_TOOL, text, "", argv=argv)
    digest, final = render_run_digest(
        store, ws, manifest,
        # Explicit, never None: None lets text/v1 borrow the session's task
        # query as focus, which would make the digest a function of session
        # state rather than of (bytes, label, name).
        focus=focus if focus is not None else "",
        op="intake",
        record_delivery=record_delivery,
    )
    run_id = str(final["id"]).removeprefix("sha256:")
    store.lease(run_id, LEASE_REASON, ttl_days=store.retention_days)
    short = short_id(run_id)
    address = f"run:{short}#stdout"
    profile = str(final["digest"]["profile"])
    stream = final["streams"]["stdout"]

    budgets = ws.config.budgets
    budget = budgets.result_tokens if "output (complete):" in digest else budgets.digest_tokens
    digest = bounded(digest, budget, truncation_continuation=f"ctx get {address}")

    passthrough = False
    if "output (complete):" in digest:
        # A digest must pay for itself: when the wrapping costs more than the
        # content it wraps, deliver the content (redacted, like every
        # model-visible byte). The handle stays in the receipt.
        plain, redactions = sanitize_for_model(neutralize_line_breaks(text), ws.config.redaction)
        if redactions:
            plain += "\nredaction: applied [" + ", ".join(redactions) + "]"
        scaffold = len(encode_exact(digest)) - len(encode_exact(plain))
        if scaffold >= len(encode_exact(plain)):
            digest, passthrough = plain, True

    return IntakeReceipt(
        kind="text", address=address, label=label, name=name,
        bytes=int(stream["bytes"]), lines=int(stream["lines"]),
        raw_tokens=estimate_tokens(int(stream["bytes"])),
        delivered_tokens=estimate_tokens(len(encode_exact(digest))),
        profile=profile, digest=digest, passthrough=passthrough, lossy=lossy,
        encoding=encoding,
    )


def intake_path(
    store: Store,
    ws: Workspace,
    path: str | os.PathLike[str],
    *,
    label: str = "file",
    name: str | None = None,
    focus: str | None = None,
) -> IntakeReceipt:
    """Intake a file, under the same confinement ``ctx image`` applies.

    The path must resolve inside the workspace (unless the workspace config
    sets ``allow_outside_root``) and must not be excluded by the ignore /
    secret-path policy under either its own name or its target's. A file
    elsewhere -- a download, an attachment -- is handed over explicitly on
    stdin instead (``ctx intake - < FILE``), which keeps the decision to read
    an out-of-tree file with the person or agent typing the redirection.
    """
    from ctx.workspace import PathEscapeError, WorkspaceError

    try:
        full = ws.confine(str(path), must_exist=True)
    except PathEscapeError as exc:
        raise IntakeError(
            f"{exc}; to intake a file outside the workspace, pipe it: ctx intake - < FILE"
        ) from None
    except WorkspaceError as exc:
        raise IntakeError(str(exc)) from None
    asked = ws.relativize_as_asked(str(path))
    for candidate in (asked, ws.relativize(full)):
        if ws.is_ignored(candidate):
            raise IntakeError(f"path is excluded from capture by policy: {candidate}")
    if not full.is_file():
        raise IntakeError(f"not a file: {asked}")
    try:
        data = full.read_bytes()
    except OSError as exc:
        raise IntakeError(f"cannot read {asked}: {exc.strerror or exc}") from None
    return intake_bytes(store, ws, data, label=label,
                        name=name if name is not None else Path(asked).name, focus=focus)


# ------------------------------------------------------------- chunk paging
def render_chunk_page(store: Store, ws: Workspace, ref_text: str, start: int = 1) -> str:
    """Every chunk of a stored text stream, one bounded page at a time.

    The digest lists the first, last and signal-bearing chunks; this lists
    all of them from ``start`` on, with the same span ids, until the result
    budget is spent, and names the next page. Works on any text ``run:``
    stream or ``blob:``, not only on intakes.
    """
    from ctx import bounds
    from ctx.digest.base import MAX_PARSE_BYTES
    from ctx.digest.intakeprof import (
        SecretView, build_map, chunk_row, mappable_text, mint_chunk_span, unmapped_tail,
    )
    from ctx.refs import RefError, parse_ref

    try:
        ref = parse_ref(ref_text)
    except RefError as exc:
        raise IntakeError(str(exc)) from None
    if ref.workspace_alias:
        raise IntakeError("--chunks does not follow ws: aliases; run it in that workspace")
    if ref.kind == "run":
        manifest = store.get_manifest(ref.id or "")
        stream = ref.stream or "stdout"
        meta = manifest["streams"].get(stream)
        if meta is None:
            raise IntakeError(f"run:{short_id(manifest['id'])} has no stream {stream!r}")
        blob = store.resolve_id(str(meta["blob"]).removeprefix("sha256:"), kinds=("blob",))
        handle = f"run:{short_id(manifest['id'])}#{stream}"
    elif ref.kind == "blob":
        blob = store.resolve_id(ref.id or "", kinds=("blob",))
        handle = f"blob:{short_id(blob)}"
    else:
        raise IntakeError("--chunks takes a run: or blob: handle")

    path = store.blob_path(blob)
    size = path.stat().st_size
    with path.open("rb") as fh:
        data = fh.read(MAX_PARSE_BYTES)
    if b"\x00" in data[:8192]:
        raise IntakeError(f"{handle} is binary: it has no chunk map; use ctx get {handle} --bytes A:B")
    if ref.kind == "run":
        total_lines = int(meta["lines"])
    else:
        total_lines = data.count(b"\n") + (0 if (not data or data.endswith(b"\n")) else 1)
    budgets = ws.config.budgets
    policy = ws.config.redaction
    partial = size > MAX_PARSE_BYTES
    text = mappable_text(data.decode("utf-8", "replace"), not partial)
    # Redaction sees the whole mapped text before any row is cut from it.
    # Rows are displayed through a view that redacts each slice in context.
    secrets = SecretView(text, policy, cut_mid_line=partial and not text.endswith("\n"))
    chunks = build_map(text, total_lines, budgets)
    n = len(chunks)
    if n == 0:
        return f"[ctx intake chunks {handle}]\nchunks: 0 (empty)"
    if start < 1 or start > n:
        raise IntakeError(f"--from {start} is outside the map: chunks are #1-#{n}")

    def register(kind: str, **kw: Any) -> str:
        return store.register_span(blob, kind, **kw)

    scope = ""
    if partial:
        tail_text, tail_cmd = unmapped_tail(text, chunks, total_lines, size, handle, budgets)
        scope = (
            f" · mapped: bytes 1-{fmt_int(chunks[-1].end_byte)} · {tail_text}, "
            f"reach it with {tail_cmd}"
        )

    # Rows are redacted one by one as they are added, so the page is fitted
    # on the bytes it will emit, and the continuation names the chunk after
    # the last row actually emitted.
    limit = bounds.budget_bytes(budgets.result_tokens)
    rows: list[str] = []
    fired: set[str] = set()

    def render(rows: list[str], fired: set[str]) -> str:
        end = start + len(rows) - 1
        lines = [
            f"[ctx intake chunks {handle}]",
            f"chunks: {fmt_int(n)} · showing #{start}-#{end} (! rows show their signal line){scope}",
            *rows,
        ]
        if fired:
            lines.append("redaction: applied [" + ", ".join(sorted(fired)) + "]")
        if end < n:
            lines.append(f"next: ctx intake --chunks {handle} --from {end + 1}")
        return "\n".join(lines)

    for chunk in chunks[start - 1:]:
        row, names = sanitize_for_model(
            chunk_row(chunk, mint_chunk_span(register, chunk), view=secrets), policy)
        from ctx.textutil import shown_marker_names

        names = list(names) + shown_marker_names(row, secrets.fired)
        trial_fired = fired | set(names)
        if rows and len(encode_exact(render(rows + [row], trial_fired))) > limit:
            break
        rows.append(row)
        fired = trial_fired
    return render(rows, fired)


# ---------------------------------------------------------------- clipboard
# (tool, argv) in probe order. Each is tried only when installed; one that is
# installed but fails (wl-paste outside Wayland, xclip without a display)
# falls through to the next. Absence of all of them is a declared outcome.
CLIPBOARD_READERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("pbpaste", ("pbpaste",)),
    ("wl-paste", ("wl-paste", "--no-newline")),
    ("xclip", ("xclip", "-selection", "clipboard", "-out")),
    ("xsel", ("xsel", "--clipboard", "--output")),
    ("powershell", ("powershell", "-NoProfile", "-Command",
                    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw")),
    ("powershell.exe", ("powershell.exe", "-NoProfile", "-Command",
                        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw")),
)
CLIPBOARD_WRITERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("pbcopy", ("pbcopy",)),
    ("wl-copy", ("wl-copy",)),
    ("xclip", ("xclip", "-selection", "clipboard", "-in")),
    ("xsel", ("xsel", "--clipboard", "--input")),
    ("powershell", ("powershell", "-NoProfile", "-Command",
                    "[Console]::InputEncoding=[Text.Encoding]::UTF8; Set-Clipboard -Value ([Console]::In.ReadToEnd())")),
    ("powershell.exe", ("powershell.exe", "-NoProfile", "-Command",
                        "[Console]::InputEncoding=[Text.Encoding]::UTF8; Set-Clipboard -Value ([Console]::In.ReadToEnd())")),
)
_CLIPBOARD_TIMEOUT = 10

# Indirection points so tests can stand in for the external tools.
_which = shutil.which
_run = subprocess.run


def _try_tools(table, payload: bytes | None) -> tuple[str, bytes]:
    tried: list[str] = []
    for tool, argv in table:
        exe = _which(argv[0])
        if not exe:
            continue
        tried.append(tool)
        try:
            proc = _run([exe, *argv[1:]], input=payload, capture_output=True,
                        timeout=_CLIPBOARD_TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0:
            return tool, proc.stdout or b""
    names = ", ".join(t for t, _ in table)
    if tried:
        raise ClipboardUnavailable(f"every clipboard tool failed (tried {', '.join(tried)})")
    raise ClipboardUnavailable(f"no clipboard tool found (looked for {names})")


def read_clipboard() -> tuple[str, bytes]:
    """(tool used, clipboard bytes). Raises :class:`ClipboardUnavailable`."""
    tool, data = _try_tools(CLIPBOARD_READERS, None)
    if tool.startswith("powershell"):
        data = data.replace(b"\r\n", b"\n")
    return tool, data


def write_clipboard(text: str) -> str:
    """Put ``text`` on the clipboard; returns the tool used. Raises
    :class:`ClipboardUnavailable`."""
    return _try_tools(CLIPBOARD_WRITERS, encode_exact(text))[0]


__all__ = [
    "INTAKE_SCHEMA", "LEASE_REASON", "IntakeError", "ClipboardUnavailable",
    "IntakeReceipt", "binary_kind", "describe_binary", "intake_bytes", "intake_path",
    "render_chunk_page", "read_clipboard", "write_clipboard",
]
