"""Acceptance: optional Anvil enrichment of generated MCP SDKs.

`anvil adopt` adds intent examples and an independent confirmation verdict.
Under test: discovery ($ANVIL_BIN, PATH); env reaches Anvil through the
subprocess environment, never argv; confirmation is OR'ed (Anvil can make a
tool stricter, never looser); `require` without Anvil refuses before any
server is spawned; an Anvil failure under `auto` falls back to native.
Hermetic: a fake `anvil` executable writing the files the real CLI writes
(packages/cli/src/commands/adopt.ts: mcp-surface.json, air.json,
capabilities.json, ...).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from test_mcp_sdk import SECRET, make_ws, starts

FAKE_ANVIL = r'''
import json, os, sys
args = sys.argv[1:]
log = os.environ["FAKE_ANVIL_LOG"]
with open(log, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": args,
                         "token": os.environ.get("GITHUB_TOKEN") == os.environ.get("FAKE_EXPECT")}) + "\n")
if os.environ.get("FAKE_ANVIL_MODE") == "fail":
    print(json.dumps({"reportType": "anvil.adopt-error", "code": "adopt_mcp_no_tools",
                      "message": "mcp/no_tools: server gone"}))
    sys.exit(2)
assert args[0] == "adopt" and args[1].startswith("stdio:"), args
out = args[args.index("--out") + 1]
os.makedirs(out, exist_ok=True)
def w(name, doc):
    with open(os.path.join(out, name), "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
mode = os.environ.get("FAKE_ANVIL_MODE")
with open(args[1].split()[-2], encoding="utf-8") as src:
    tools = json.load(src)
if mode == "partial":
    tools = tools[:2]
elif mode == "changed":
    tools[0]["outputSchema"] = {"type": "object", "properties": {"id": {"type": "number"}}}
w("mcp-surface.json", {"schemaVersion": 1, "digest": "d1g3st", "tools": tools})
ops = [
    {"id": "fake.search_code", "mcp": {"toolName": "search_code"},
     "confirmation": {"required": True}, "skill": {"intentExamples": ["find snippets"]}},
    {"id": "fake.create_issue", "mcp": {"toolName": "create-issue"},
     "confirmation": {"required": False}, "skill": {"intentExamples": ["file bug"]}}]
if mode != "missing-verdict":
    ops.extend({"id": "fake." + t["name"], "mcp": {"toolName": t["name"]},
                "confirmation": {"required": False}} for t in tools[2:])
w("air.json", {"operations": 42 if mode == "malformed" else ops})
w("capabilities.json", [{"id": "fake.adopted", "operationIds": ["fake.search_code"],
                         "intents": ["grep repository"],
                         "safetyProfile": {"confirmationRequiredOps": []}}])
w("surface-signature.json", {})
w("adoption-plan.json", {})
print(json.dumps({"schemaVersion": 1, "reportType": "anvil.adoption", "operations": [
    {"tool": "search_code", "confirmationRequired": True},
    {"tool": "create-issue", "confirmationRequired": False}]}))
'''


def install_fake_anvil(tmp_path: Path, monkeypatch, *, mode: str = "ok") -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    exe = bindir / "anvil"
    exe.write_text(f"#!{sys.executable}\n{FAKE_ANVIL}", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.delenv("ANVIL_BIN", raising=False)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_ANVIL_LOG", str(tmp_path / "anvil.log"))
    monkeypatch.setenv("FAKE_EXPECT", SECRET)
    monkeypatch.setenv("FAKE_ANVIL_MODE", mode)
    return exe


def anvil_calls(tmp_path: Path) -> list[dict]:
    log = tmp_path / "anvil.log"
    if not log.exists():
        return []
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]


def _record(mcp_sdk) -> dict:
    return json.loads((mcp_sdk.sdk_path() / "servers" / "github.json").read_text(encoding="utf-8"))


def test_available_prefers_anvil_bin_then_path(tmp_path, monkeypatch):
    from ctx import anvil_bridge

    exe = install_fake_anvil(tmp_path, monkeypatch)
    assert anvil_bridge.available() == str(exe)
    monkeypatch.setenv("ANVIL_BIN", str(exe))
    assert anvil_bridge.available() == str(exe)
    monkeypatch.setenv("ANVIL_BIN", str(tmp_path / "missing"))
    assert anvil_bridge.available() is None  # an explicit bad path is not overridden


def test_endpoint_refuses_unsplittable_argv():
    from ctx import anvil_bridge

    assert anvil_bridge.endpoint_for(["node", "srv.js"]) == "stdio:node srv.js"
    assert anvil_bridge.endpoint_for(["node", "my server.js"]) is None
    assert anvil_bridge.endpoint_for(["node", ""]) is None
    assert anvil_bridge.endpoint_for([]) is None


def test_auto_enriches_and_never_weakens_confirmation(tmp_path, monkeypatch):
    from ctx import mcp_sdk

    ws = make_ws(tmp_path, monkeypatch)
    install_fake_anvil(tmp_path, monkeypatch)
    rows = {r["name"]: r for r in mcp_sdk.build_all(ws, use_anvil="auto")}
    assert rows["github"]["status"] == "built" and rows["github"]["provenance"] == "anvil"
    rec = _record(mcp_sdk)
    assert rec["provenance"] == "anvil" and rec["anvil_digest"] == "d1g3st"
    tools = {t["name"]: t for t in rec["tools"]}
    # Anvil marks the read-only tool confirm-required: stricter wins.
    assert tools["search_code"]["confirm_required"] is True
    # Anvil says create-issue needs no confirmation: ignored, ours holds.
    assert tools["create-issue"]["confirm_required"] is True
    assert {"find", "snippets", "grep", "repository"} <= set(tools["search_code"]["terms"])
    assert "bug" in tools["create-issue"]["terms"]
    calls = anvil_calls(tmp_path)
    assert len(calls) == 1 and calls[0]["token"] is True  # env via the environment
    assert SECRET not in json.dumps(calls[0]["argv"])  # never via argv
    assert calls[0]["argv"][-1] == "--json"
    src = (mcp_sdk.sdk_path() / "ctx_sdk" / "github.py").read_text(encoding="utf-8")
    assert "def search_code(*, q: str, limit: int = _UNSET, confirm: bool = False)" in src


def test_require_without_anvil_refuses_before_spawn(tmp_path, monkeypatch):
    from ctx import mcp_sdk

    ws = make_ws(tmp_path, monkeypatch)  # ANVIL_BIN points at a missing file
    rows = {r["name"]: r for r in mcp_sdk.build_all(ws, use_anvil="require")}
    assert rows["github"]["status"] == "refused"
    assert "anvil required" in rows["github"]["reason"]
    assert starts(ws) == 0
    assert not (mcp_sdk.sdk_path() / "ctx_sdk" / "github.py").exists()


def test_anvil_failure_auto_falls_back_require_refuses(tmp_path, monkeypatch):
    from ctx import mcp_sdk

    ws = make_ws(tmp_path, monkeypatch)
    install_fake_anvil(tmp_path, monkeypatch, mode="fail")
    rows = {r["name"]: r for r in mcp_sdk.build_all(ws, use_anvil="auto")}
    assert rows["github"]["status"] == "built" and rows["github"]["provenance"] == "native"
    assert "anvil adopt exit 2" in rows["github"]["reason"]
    assert "server gone" in rows["github"]["reason"]
    rows = {r["name"]: r for r in mcp_sdk.build_all(ws, use_anvil="require")}
    assert rows["github"]["status"] == "refused" and rows["github"]["reason"].startswith("anvil:")


def test_never_skips_anvil(tmp_path, monkeypatch):
    from ctx import mcp_sdk

    ws = make_ws(tmp_path, monkeypatch)
    install_fake_anvil(tmp_path, monkeypatch)
    mcp_sdk.build_all(ws, use_anvil="never")
    assert anvil_calls(tmp_path) == []
    assert _record(mcp_sdk)["provenance"] == "native"


@pytest.mark.parametrize("mode", ["partial", "missing-verdict", "changed", "malformed"])
def test_require_checks_the_same_tools_and_preserves_last_good_sdk(tmp_path, monkeypatch, mode):
    from ctx import mcp_sdk

    ws = make_ws(tmp_path, monkeypatch)
    install_fake_anvil(tmp_path, monkeypatch)
    (first,) = mcp_sdk.build_all(ws, servers=["github"], use_anvil="require")
    assert first["status"] == "built" and first["provenance"] == "anvil"
    rec = _record(mcp_sdk)
    monkeypatch.setenv("FAKE_ANVIL_MODE", mode)
    (row,) = mcp_sdk.build_all(ws, servers=["github"], use_anvil="require")
    assert row["status"] == "refused" and "anvil:" in row["reason"]
    assert _record(mcp_sdk) == rec


def test_partial_auto_never_claims_complete_anvil_coverage(tmp_path, monkeypatch):
    from ctx import mcp_sdk

    ws = make_ws(tmp_path, monkeypatch)
    install_fake_anvil(tmp_path, monkeypatch, mode="partial")
    (row,) = mcp_sdk.build_all(ws, servers=["github"], use_anvil="auto")
    assert row["status"] == "built" and row["provenance"] == "native"
    assert "incomplete" in row["reason"]
    rec = _record(mcp_sdk)
    assert "anvil_digest" not in rec
    assert next(t for t in rec["tools"] if t["name"] == "search_code")["confirm_required"]
