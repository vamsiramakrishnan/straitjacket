"""Runtime behind the generated ``ctx_sdk`` modules.

A generated function calls :func:`call`. Nothing about the server's launch is
taken from the catalog except its identity: at call time the server is
re-resolved from the LIVE MCP config (``ctx.surface.mcp_server_specs``) by
name, host and source; its env values and cwd come from that live entry, and
the call is refused when the live argv no longer hashes to the record's
``argv_sha256`` (the config changed since ``ctx skill sdk-build``). One
backend connection per server is reused for the life of the process and
closed at exit.
"""

from __future__ import annotations

import atexit
import os
import threading
from pathlib import Path
from typing import Any

CALL_TIMEOUT_S = 60.0


class _Unset:
    """Sentinel for an optional SDK argument the caller did not pass."""

    def __repr__(self) -> str:
        return "UNSET"

    def __bool__(self) -> bool:
        return False


UNSET = _Unset()


class SDKError(RuntimeError):
    """A generated SDK call was refused or failed."""


class ConfirmationRequired(SDKError):
    """A mutation tool was called without ``confirm=True``."""


class ConfigChanged(SDKError):
    """The live MCP config no longer matches the generated SDK."""


class NotApproved(SDKError):
    """The server is configured but not approved to run."""


class ServerUnavailable(SDKError):
    """The server could not be started or did not answer."""


class ToolError(SDKError):
    """The server answered the call with ``isError``."""


class ToolOutcomeUnknown(ToolError):
    """A non-read-only call was transmitted but received no reply before timeout/EOF."""


_BACKENDS: dict[str, Any] = {}
_LOCK = threading.Lock()
_REBUILD = "run ctx skill sdk-build"


def _close_all() -> None:
    with _LOCK:
        backends = list(_BACKENDS.values())
        _BACKENDS.clear()
    for backend in backends:
        try:
            backend.close()
        except Exception:  # noqa: BLE001, S110 - best-effort close at interpreter exit
            pass


atexit.register(_close_all)


def _record(server: str) -> dict[str, Any]:
    from ctx.mcp_sdk import load_record

    rec = load_record(server)
    if rec is None:
        raise SDKError(f"no SDK record for MCP server {server!r}; {_REBUILD}")
    return rec


def _live_spec(rec: dict[str, Any]) -> Any:
    """The live config entry the record was built from, verified unchanged."""
    from ctx import surface
    from ctx.mcp_sdk import argv_sha256

    ws = Path(str(rec.get("workspace") or os.getcwd()))
    match = next((s for s in surface.mcp_server_specs(ws)
                  if s.name == rec["name"] and s.host == rec.get("host")
                  and s.source == rec.get("source")), None)
    if match is None:
        raise ConfigChanged(f"MCP server {rec['name']!r} is no longer configured "
                            f"({rec.get('host')}:{rec.get('scope')}); {_REBUILD}")
    if match.transport != "stdio" or argv_sha256(match.argv) != rec.get("argv_sha256"):
        raise ConfigChanged(f"config changed; {_REBUILD} (MCP server {rec['name']!r} "
                            "no longer matches its SDK build)")
    if not surface._is_runnable_server(match):
        raise NotApproved(f"MCP server {rec['name']!r} is not approved to run")
    return match


def _backend(server: str, spec: Any, timeout: float) -> Any:
    from ctx import surface
    from ctx.surface_gateway import MCPBackend

    argv, env, cwd = surface.spawn_params(spec)
    with _LOCK:
        backend = _BACKENDS.get(server)
        if backend is None or backend.argv != argv or backend.cwd != cwd:
            if backend is not None:
                backend.close()
            backend = MCPBackend(server, argv, timeout=timeout, env=env, cwd=cwd)
            _BACKENDS[server] = backend
        return backend


def _text(result: dict[str, Any]) -> str:
    raw = result.get("content")
    blocks: list[Any] = raw if isinstance(raw, list) else []
    return "\n".join(str(b.get("text", "")) for b in blocks
                     if isinstance(b, dict) and b.get("type") == "text")


def call(server: str, tool: str, arguments: dict[str, Any] | None = None, *,
         confirm: bool = False, mutation: bool = True) -> Any:
    """Call ``tool`` on the MCP server ``server`` (its configured name).

    A mutation (``mutation=True``, or a tool the record marks
    ``confirm_required``) without ``confirm=True`` raises
    :class:`ConfirmationRequired` before anything is spawned. Returns the
    result's ``structuredContent`` when present, else its joined text blocks;
    an ``isError`` result raises :class:`ToolOutcomeUnknown` when a
    non-read-only call was sent without response, else :class:`ToolError`."""
    if mutation and confirm is not True:
        raise ConfirmationRequired(f"{server}.{tool} may mutate state; pass confirm=True")
    rec = _record(server)
    spec_tool = next((t for t in rec.get("tools") or [] if t.get("name") == tool), None)
    if spec_tool is None:
        raise SDKError(f"MCP server {server!r} has no tool {tool!r} in its SDK record; {_REBUILD}")
    # The record is authoritative: a caller cannot downgrade a mutation.
    if spec_tool.get("confirm_required", True) and confirm is not True:
        raise ConfirmationRequired(f"{server}.{tool} may mutate state; pass confirm=True")
    spec = _live_spec(rec)
    try:
        timeout = float(os.environ.get("CTX_SDK_TIMEOUT") or CALL_TIMEOUT_S)
    except ValueError:
        timeout = CALL_TIMEOUT_S
    args = {k: v for k, v in (arguments or {}).items() if v is not UNSET}
    result = _backend(server, spec, timeout).call(tool, args)
    if not isinstance(result, dict):
        raise ServerUnavailable(f"{server}.{tool}: malformed result")
    if result.get("isError"):
        meta = result.get("_meta")
        if (isinstance(meta, dict) and meta.get("outcomeUnknown")) or result.get("outcomeUnknown"):
            raise ToolOutcomeUnknown(_text(result) or f"{server}.{tool}: outcome unknown")
        raise ToolError(_text(result) or f"{server}.{tool} failed")
    if "structuredContent" in result:
        return result["structuredContent"]
    return _text(result)
