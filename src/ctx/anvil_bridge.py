"""Optional Anvil enrichment for generated MCP SDKs.

`anvil adopt <endpoint> --out DIR --json` captures an MCP server's advertised
tools and classifies each one conservatively (absent a ``readOnlyHint`` a tool
is a non-idempotent mutation that requires confirmation). ctx already applies
the same rule natively; Anvil adds what the server's annotations cannot say on
their own: intent examples and a second, independent confirmation verdict.

Contract with ``ctx.mcp_sdk``:

* ``available()`` names the binary (``$ANVIL_BIN``, else ``anvil`` on PATH).
* ``adopt(argv, env=..., cwd=...)`` returns per-tool facts read from the files
  Anvil writes (``mcp-surface.json``, ``air.json``, ``capabilities.json``) and
  its ``--json`` report. Confirmation is OR'ed across every source: a tool any
  source marks as confirm-required stays confirm-required. Anvil can only make
  a tool stricter, never looser.
* Environment values travel in the subprocess environment, never in argv; the
  temp output directory is removed afterwards. Nothing Anvil prints is echoed
  beyond a short, redaction-clipped reason.

Anvil splits a stdio endpoint on whitespace (``packages/harness/src/
mcp-probe.ts``), so an argv with an argument containing whitespace cannot be
expressed faithfully; that case is declined rather than mangled.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

ADOPT_TIMEOUT_S = 60.0
_REASON_CHARS = 200

# The files `anvil adopt --out` writes (packages/cli/src/commands/adopt.ts).
SURFACE_FILE = "mcp-surface.json"
AIR_FILE = "air.json"
CAPABILITIES_FILE = "capabilities.json"


def available() -> str | None:
    """Path of the Anvil executable, or None. ``$ANVIL_BIN`` wins and must be
    an executable file; otherwise ``anvil`` is looked up on PATH."""
    explicit = os.environ.get("ANVIL_BIN")
    if explicit:
        return explicit if os.path.isfile(explicit) and os.access(explicit, os.X_OK) else None
    return shutil.which("anvil")


def endpoint_for(argv: list[str]) -> str | None:
    """The ``stdio:`` endpoint Anvil would split back into ``argv``, or None
    when that split would not reproduce it (an empty or whitespace-bearing
    argument)."""
    if not argv or any(not a or any(c.isspace() for c in a) for a in argv):
        return None
    return "stdio:" + " ".join(argv)


def _clip(text: str) -> str:
    from ctx.textutil import clip_redacting

    return clip_redacting(" ".join(text.split()), _REASON_CHARS)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _dict(doc: Any, key: str) -> dict[str, Any]:
    value = doc.get(key) if isinstance(doc, dict) else None
    return value if isinstance(value, dict) else {}


def _str_list(value: Any) -> list[str]:
    return [str(v) for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _rows(doc: Any, key: str) -> list[Any]:
    value = doc.get(key) if isinstance(doc, dict) else None
    return value if isinstance(value, list) else []


def _matches(expected: list[dict[str, Any]], surface: Any, air: Any) -> bool:
    """The two stdio probes must describe the same tools, each with an AIR verdict."""
    captured = surface.get("tools") if isinstance(surface, dict) else None
    operations = air.get("operations") if isinstance(air, dict) else None
    if not isinstance(captured, list) or not isinstance(operations, list):
        return False
    if len(captured) != len(expected) or len(operations) != len(expected):
        return False
    if not isinstance(surface.get("digest"), str) or not surface["digest"]:
        return False

    def contract(tool: dict[str, Any]) -> str:
        fields = ("name", "inputSchema", "outputSchema", "annotations", "description", "title")
        return json.dumps({k: tool[k] for k in fields if k in tool}, sort_keys=True)

    if not all(isinstance(t, dict) for t in captured):
        return False
    if sorted(map(contract, expected)) != sorted(map(contract, captured)):
        return False
    classified = {_dict(op, "mcp").get("toolName") for op in operations
                  if isinstance(_dict(op, "mcp").get("toolName"), str)
                  and isinstance(_dict(op, "confirmation").get("required"), bool)}
    return classified == {t["name"] for t in expected}


def _facts(out_dir: Path, report: Any, surface: Any, air: Any) -> dict[str, dict[str, Any]]:
    """Per-tool facts merged from every artifact Anvil wrote."""
    tools: dict[str, dict[str, Any]] = {}

    def entry(name: str) -> dict[str, Any]:
        return tools.setdefault(name, {"confirm_required": False, "intent_examples": [],
                                       "read_only": None, "destructive": None})

    def confirm(name: str, flag: Any) -> None:
        if flag is True:
            entry(name)["confirm_required"] = True
        else:
            entry(name)

    def intents(name: str, values: list[str]) -> None:
        cur = entry(name)["intent_examples"]
        cur.extend(v for v in values if v not in cur)

    for tool in _rows(surface, "tools"):
        if isinstance(tool, dict) and isinstance(tool.get("name"), str):
            ann = _dict(tool, "annotations")
            e = entry(tool["name"])
            e["read_only"] = ann.get("readOnlyHint") is True
            e["destructive"] = ann.get("destructiveHint") is True
            # Anvil's own rule, applied to the captured annotations as well.
            confirm(tool["name"], ann.get("readOnlyHint") is not True)

    op_tool: dict[str, str] = {}
    for op in _rows(air, "operations"):
        if not isinstance(op, dict):
            continue
        mcp = _dict(op, "mcp")
        name = mcp.get("toolName") if isinstance(mcp.get("toolName"), str) else None
        if name is None:
            continue
        if isinstance(op.get("id"), str):
            op_tool[op["id"]] = name
        conf = _dict(op, "confirmation")
        confirm(name, conf.get("required"))
        skill = _dict(op, "skill")
        intents(name, _str_list(skill.get("intentExamples")))

    caps = _read_json(out_dir / CAPABILITIES_FILE)
    for cap in caps if isinstance(caps, list) else []:
        if not isinstance(cap, dict):
            continue
        members = [op_tool[i] for i in _str_list(cap.get("operationIds")) if i in op_tool]
        for name in members:
            intents(name, _str_list(cap.get("intents")))
        safety = _dict(cap, "safetyProfile")
        for op_id in _str_list(safety.get("confirmationRequiredOps")):
            if op_id in op_tool:
                confirm(op_tool[op_id], True)

    for op in _rows(report, "operations"):
        if isinstance(op, dict) and isinstance(op.get("tool"), str):
            confirm(op["tool"], op.get("confirmationRequired"))
    return tools


def adopt(argv: list[str], *, env: dict[str, str] | None = None, cwd: str | None = None,
          timeout: float = ADOPT_TIMEOUT_S, binary: str | None = None,
          expected_tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Run ``anvil adopt`` on a stdio server.

    Returns ``{"ok": True, "tools": {name: facts}, "digest": str|None}`` or
    ``{"ok": False, "reason": str}``. Never raises for an Anvil failure."""
    exe = binary or available()
    if not exe:
        return {"ok": False, "reason": "anvil not available"}
    endpoint = endpoint_for(argv)
    if endpoint is None:
        return {"ok": False, "reason": "argv has an argument anvil's stdio endpoint cannot carry"}
    with tempfile.TemporaryDirectory(prefix="ctx-anvil-") as tmp:
        out_dir = Path(tmp) / "adopted"
        try:
            proc = subprocess.run(
                [exe, "adopt", endpoint, "--out", str(out_dir), "--json"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=timeout, env=env, cwd=cwd or None, check=False,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "reason": f"anvil adopt timed out after {timeout:g}s"}
        except OSError as exc:
            return {"ok": False, "reason": f"anvil adopt could not start ({type(exc).__name__})"}
        try:
            report = json.loads(proc.stdout) if proc.stdout.strip() else None
        except ValueError:
            report = None
        if proc.returncode != 0:
            msg = report.get("message") if isinstance(report, dict) else None
            return {"ok": False, "reason": _clip(f"anvil adopt exit {proc.returncode}: "
                                                 f"{msg or 'refused'}")}
        if not out_dir.is_dir():
            return {"ok": False, "reason": "anvil adopt wrote no artifacts"}
        surface = _read_json(out_dir / SURFACE_FILE)
        air = _read_json(out_dir / AIR_FILE)
        tools = _facts(out_dir, report, surface, air)
        if expected_tools is not None and not _matches(expected_tools, surface, air):
            # Keep only stricter confirmation rules for a native fallback. Intent
            # examples and the digest may belong to a different server revision.
            return {"ok": False, "reason": "incomplete or changed MCP surface or AIR verdicts",
                    "tools": {n: {"confirm_required": True} for n, t in tools.items()
                              if t["confirm_required"]}}
        digest = surface.get("digest") if isinstance(surface, dict) else None
    if not tools:
        return {"ok": False, "reason": "anvil adopt captured no tools"}
    return {"ok": True, "tools": tools, "digest": digest if isinstance(digest, str) else None}
