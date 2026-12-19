"""Local compression and deterministic prompt wrapping; no model requests."""

from __future__ import annotations

import sys


_HANDLE_PREFIXES = ("run:", "blob:", "snapshot:", "checkpoint:", "ws:")


def _run_stream_text(store, ws, info: dict) -> str:
    """A run stream's text; a capped stream's bytes beside its cuts blanked,
    as every reader of it blanks them, so neither the compressed text nor
    the ``blob:`` it stores for ``retrieve`` holds what they hide."""
    from ctx.capture import CapMap, cut_masked_read

    stored = store.get_blob(str(info["blob"]).removeprefix("sha256:"))
    read = cut_masked_read(CapMap.of(info), lambda a, b: stored[a:b], ws.config.redaction)
    return read(0, len(stored)).decode("utf-8", "replace")


def _read_handle_text(ws, store, spec: str) -> str:
    from ctx._retrieval.common import _routed_workspace
    from ctx.checkpoint import render_checkpoint
    from ctx.refs import RefError, parse_ref

    ref = parse_ref(spec)
    with _routed_workspace(store, ws, ref) as (target_store, target_ws):
        if ref.kind == "blob":
            return target_store.get_blob(ref.id or "").decode("utf-8", "replace")
        if ref.kind == "snapshot":
            manifest = target_store.get_manifest(ref.id or "")
            if manifest.get("schema") != "ctx.snapshot/v1" or "blob" not in manifest:
                raise RefError(
                    f"expected snapshot:<id> (ctx.snapshot/v1), got {manifest.get('schema') or 'unknown'!r}"
                )
            blob_id = str(manifest["blob"]).removeprefix("sha256:")
            return target_store.get_blob(blob_id).decode("utf-8", "replace")
        if ref.kind == "run":
            manifest = target_store.get_manifest(ref.id or "")
            if manifest.get("schema") != "ctx.invocation/v1" or not isinstance(manifest.get("streams"), dict):
                raise RefError(
                    f"expected run:<id> (ctx.invocation/v1), got {manifest.get('schema') or 'unknown'!r}"
                )
            streams = manifest["streams"]
            if ref.stream:
                info = streams.get(ref.stream)
                if not isinstance(info, dict) or "blob" not in info:
                    raise RefError(f"run has no stream {ref.stream!r}")
                return _run_stream_text(target_store, target_ws, info)
            parts: list[str] = []
            for stream_name in ("stdout", "stderr"):
                info = streams.get(stream_name)
                if isinstance(info, dict) and info.get("blob"):
                    chunk = _run_stream_text(target_store, target_ws, info)
                    if chunk:
                        parts.append(chunk)
            return "\n".join(parts)
        if ref.kind == "checkpoint":
            manifest = target_store.get_manifest(ref.id or "")
            if manifest.get("schema") != "ctx.checkpoint/v1":
                raise RefError(
                    f"expected checkpoint:<id> (ctx.checkpoint/v1), got {manifest.get('schema') or 'unknown'!r}"
                )
            cp_id = str(manifest.get("id") or ref.id or "").removeprefix("sha256:")
            return render_checkpoint(target_ws, cp_id, manifest)
        raise RefError(f"unsupported handle for compress: {spec!r}")


def _read_confined_text(ws, store, spec: str, *, allow_handle: bool) -> str:
    from ctx.workspace import WorkspaceError

    if allow_handle and spec.startswith(_HANDLE_PREFIXES):
        return _read_handle_text(ws, store, spec)
    raw_path = spec.removeprefix("repo:") if spec.startswith("repo:") else spec
    resolved = ws.confine(raw_path, must_exist=True)
    rel_asked = ws.relativize_as_asked(raw_path)
    rel_real = ws.relativize(resolved)
    if ws.is_ignored(rel_asked) or ws.is_ignored(rel_real):
        raise WorkspaceError(f"path excluded by policy: {rel_asked}")
    return resolved.read_bytes().decode("utf-8")


def cmd_compress(ws, ns):
    import json

    from ctx._retrieval.common import RetrievalError
    from ctx.context_compression import cache_wrap, compress_stored
    from ctx.refs import RefError
    from ctx.store import Store, StoreError
    from ctx.textutil import redact_strings
    from ctx.workspace import WorkspaceError

    store = Store(
        ws.workspace_id,
        retention_days=ws.config.store.retention_days,
        workspace_root=ws.root,
    )
    try:
        text = _read_confined_text(ws, store, ns.file, allow_handle=True)
        result = compress_stored(store, text, ns.query, ns.budget_bytes, tuple(ns.require_line))
        policy = ws.config.redaction
        visible = redact_strings(result, policy)
        if ns.cache_prefix:
            # The digest and the serialized prompt must describe the same visible bytes.
            reference = _read_confined_text(ws, store, ns.cache_prefix, allow_handle=True)
            visible["cache_wrap"] = cache_wrap(
                redact_strings(reference, policy),
                visible["text"],
                redact_strings(ns.query, policy),
            )
        print(json.dumps(visible, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "selected" else 3
    except (OSError, ValueError, WorkspaceError, StoreError, RefError, RetrievalError) as exc:
        print(f"ctx compress: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()
