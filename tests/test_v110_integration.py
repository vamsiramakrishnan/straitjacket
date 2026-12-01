"""End-to-end CLI and MCP integration tests for Straitjacket v1.1.0."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from ctx.wire import decode_cx1, is_cx1


def _run_ctx(ws: Path, *args: str, env_extra: dict[str, str] | None = None, stdin_text: str | None = None):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    env["CTX_STATE_HOME"] = str(ws.parent / "state")
    env.pop("CTX_WIRE", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-P", "-m", "ctx", "--workspace", str(ws), *args],
        cwd=ws,
        env=env,
        input=stdin_text,
        text=True,
        capture_output=True,
        timeout=60,
    )


def test_cli_contracts_cross_repo_json_and_cx1(tmp_path: Path):
    svc_a = tmp_path / "service-a"
    svc_b = tmp_path / "service-b"
    svc_a.mkdir()
    svc_b.mkdir()
    (svc_a / "server.py").write_text(
        '@app.get("/api/orders/{order_id}")\n'
        'def get_order(order_id):\n'
        '    return {"id": order_id}\n',
        encoding="utf-8",
    )
    (svc_b / "client.ts").write_text(
        'export async function loadOrder(id: string) {\n'
        '  return fetch(`/api/orders/${id}`);\n'
        '}\n',
        encoding="utf-8",
    )

    p_json = _run_ctx(svc_a, "contracts", "--repo", str(svc_b), "--cross-repo", "--json")
    assert p_json.returncode == 0, p_json.stderr
    data_json = json.loads(p_json.stdout)
    assert data_json["schema"] == "ctx.api-contracts/v1"
    ids = [c["contract_id"] for c in data_json["contracts"]]
    assert "http::GET::/api/orders/{param}" in ids

    p_cx1 = _run_ctx(svc_a, "contracts", "--repo", str(svc_b), "--cross-repo", "--json", "--wire", "cx1")
    assert p_cx1.returncode == 0, p_cx1.stderr
    assert is_cx1(p_cx1.stdout)
    assert decode_cx1(p_cx1.stdout) == data_json
    assert len(p_cx1.stdout.encode()) < len(p_json.stdout.encode())

    # Leading --wire cx1 before subcommand also works cleanly through _front_door.
    p_lead = _run_ctx(svc_a, "--wire", "cx1", "contracts", "--repo", str(svc_b), "--cross-repo", "--json")
    assert p_lead.returncode == 0, p_lead.stderr
    assert decode_cx1(p_lead.stdout) == data_json


def test_cli_cx1_across_doctor_gain_run_and_pack(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")

    # ctx run --json --wire cx1
    r_run = _run_ctx(repo, "run", "--json", "--wire", "cx1", "--", sys.executable, "-c", "print('hello')")
    assert r_run.returncode == 0, r_run.stderr
    assert is_cx1(r_run.stdout)
    run_obj = decode_cx1(r_run.stdout)
    assert run_obj["schema"] == "ctx.command-result/v1"
    assert run_obj["command_exit_code"] == 0

    # ctx doctor --json --compact
    r_doc = _run_ctx(repo, "doctor", "--json", "--compact")
    assert is_cx1(r_doc.stdout), r_doc.stdout + r_doc.stderr
    doc_obj = decode_cx1(r_doc.stdout)
    assert doc_obj["schema"] == "ctx.doctor/v1"
    assert isinstance(doc_obj["checks"], list)

    # ctx gain --json --wire cx1 (has the run event above)
    r_gain = _run_ctx(repo, "gain", "--json", "--wire", "cx1")
    assert r_gain.returncode == 0, r_gain.stderr
    assert is_cx1(r_gain.stdout)
    gain_obj = decode_cx1(r_gain.stdout)
    assert gain_obj["schema"] == "ctx.gain/v1"
    assert "windows" in gain_obj and set(gain_obj["windows"]) == {"today", "last_7d", "all_time"}

    # ctx pack --json --wire cx1
    r_pack = _run_ctx(repo, "pack", "greet", "--json", "--wire", "cx1")
    assert r_pack.returncode == 0, r_pack.stderr
    assert is_cx1(r_pack.stdout)
    pack_obj = decode_cx1(r_pack.stdout)
    assert pack_obj["task"] == "greet"

    # ctx tools status
    r_tools = _run_ctx(repo, "tools", "status")
    assert r_tools.returncode == 0, r_tools.stderr
    assert "ast-grep" in r_tools.stdout and "semgrep" in r_tools.stdout


def test_cli_speculative_edit_preview_and_cx1_zero_disk_writes(tmp_path: Path):
    import re

    repo = tmp_path / "repo"
    repo.mkdir()
    src = repo / "calc.py"
    original = "def add(a, b):\n    return a + b\n"
    src.write_text(original, encoding="utf-8")
    bad_rep = repo / "bad.txt"
    bad_rep.write_text("    return a +\n", encoding="utf-8")

    r_get = _run_ctx(repo, "get", "repo:calc.py", "--lines", "1:2")
    assert r_get.returncode == 0, r_get.stderr
    m = re.search(r"(snapshot:[0-9a-f]+)", r_get.stdout)
    assert m, r_get.stdout
    snap_ref = m.group(1)

    r = _run_ctx(
        repo,
        "edit",
        "replace",
        snap_ref,
        "--lines",
        "2:2",
        "--replacement-file",
        "bad.txt",
        "--speculative",
        "--wire",
        "cx1",
    )
    assert r.returncode == 0, r.stderr
    assert is_cx1(r.stdout), r.stdout
    receipt = decode_cx1(r.stdout)
    assert receipt["operation"] == "preview"
    assert receipt["speculative"] is True
    assert receipt["onDisk"] is False
    assert receipt["speculativeStatus"] == "issues"
    # Zero disk mutation guaranteed.
    assert src.read_text(encoding="utf-8") == original


def test_mcp_wire_cx1_preserves_one_tool_surface(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text("def compute(x):\n    return x * 2\n", encoding="utf-8")

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "ctx",
                "arguments": {
                    "op": "pack",
                    "options": {"task": "compute", "json": True},
                },
            },
        },
    ]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    env["CTX_STATE_HOME"] = str(tmp_path / "state")
    proc = subprocess.run(
        [sys.executable, "-P", "-m", "ctx", "mcp", "--workspace", str(repo), "--wire", "cx1"],
        cwd=repo,
        env=env,
        input="\n".join(json.dumps(r) for r in reqs) + "\n",
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    by_id = {m["id"]: m for m in replies}
    tools = by_id[2]["result"]["tools"]
    assert [t["name"] for t in tools] == ["ctx"]
    pack_text = by_id[3]["result"]["content"][0]["text"]
    assert by_id[3]["result"]["isError"] is False
    assert is_cx1(pack_text), pack_text
    assert decode_cx1(pack_text)["task"] == "compute"


def _run_ctx_raw(
    cwd: Path,
    *args: str,
    env_extra: dict[str, str] | None = None,
    stdin_text: str | None = None,
    state_dir: Path | None = None,
):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    if state_dir is not None:
        env["CTX_STATE_HOME"] = str(state_dir)
    env.pop("CTX_WIRE", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-P", "-m", "ctx", *args],
        cwd=cwd,
        env=env,
        input=stdin_text,
        text=True,
        capture_output=True,
        timeout=30,
    )


def _mcp_pack_call(
    repo: Path,
    cli_args: list[str],
    *,
    env_extra: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[int, dict]]:
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "ctx",
                "arguments": {
                    "op": "pack",
                    "options": {"task": "compute", "json": True},
                },
            },
        },
    ]
    proc = _run_ctx_raw(
        repo,
        *cli_args,
        env_extra=env_extra,
        stdin_text="\n".join(json.dumps(r) for r in reqs) + "\n",
        state_dir=repo.parent / "state",
    )
    replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    return proc, {m["id"]: m for m in replies}


def test_cli_leading_global_flags_before_mcp_and_statusline(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text("def compute(x):\n    return x * 2\n", encoding="utf-8")

    # Leading --workspace and --wire before `mcp`
    proc, by_id = _mcp_pack_call(
        repo,
        ["--workspace", str(repo), "--wire", "cx1", "mcp", "--bounded-only"],
    )
    assert proc.returncode == 0, proc.stderr
    assert by_id[2]["result"]["isError"] is False
    text = by_id[2]["result"]["content"][0]["text"]
    assert is_cx1(text), text
    assert decode_cx1(text)["task"] == "compute"

    # Leading --workspace= and --compact before `mcp`
    proc2, by_id2 = _mcp_pack_call(
        repo,
        [f"--workspace={repo}", "--compact", "mcp"],
    )
    assert proc2.returncode == 0, proc2.stderr
    assert by_id2[2]["result"]["isError"] is False
    assert is_cx1(by_id2[2]["result"]["content"][0]["text"])

    # Leading --workspace (space and `=`) and --wire/--compact before `statusline`
    sl_payload = json.dumps({"model": {"display_name": "Sonnet"}})
    for prefix in (
        ["--workspace", str(repo)],
        [f"--workspace={repo}"],
        ["--wire", "cx1", "--workspace", str(repo)],
        ["--compact", f"--workspace={repo}"],
    ):
        r_sl = _run_ctx_raw(
            tmp_path,
            *prefix,
            "statusline",
            "claude-code",
            stdin_text=sl_payload,
            state_dir=tmp_path / "state",
        )
        assert r_sl.returncode == 0, r_sl.stderr
        assert "Sonnet" in r_sl.stdout, r_sl.stdout

    # Leading --workspace before `mcp --help` and `statusline --help`
    r_mh = _run_ctx_raw(tmp_path, "--workspace", str(repo), "mcp", "--help", state_dir=tmp_path / "state")
    assert r_mh.returncode == 0
    assert "usage: ctx mcp" in r_mh.stdout

    r_sh = _run_ctx_raw(tmp_path, "--workspace", str(repo), "statusline", "--help", state_dir=tmp_path / "state")
    assert r_sh.returncode == 0
    assert "usage: ctx statusline" in r_sh.stdout


def test_cli_curated_help_with_leading_global_flags(tmp_path: Path):
    for argv in (
        ["--wire", "cx1", "help"],
        ["--wire=cx1", "help"],
        ["--wire", "cx1", "--help"],
        ["--wire=cx1", "-h"],
        ["--compact", "--help"],
        ["--compact", "help"],
        ["--workspace", str(tmp_path), "help"],
        [f"--workspace={tmp_path}", "--help"],
    ):
        proc = _run_ctx_raw(tmp_path, *argv, state_dir=tmp_path / "state")
        assert proc.returncode == 0, f"{argv}: {proc.stderr}"
        assert "Getting started:" in proc.stdout, f"{argv}: {proc.stdout}"
        assert "positional arguments:" not in proc.stdout, f"{argv}: got raw argparse wall"

    # `--help-all` / `help --all` with leading flags renders the curated full help
    for argv in (["--wire", "cx1", "help", "--all"], ["--compact", "--help-all"]):
        proc = _run_ctx_raw(tmp_path, *argv, state_dir=tmp_path / "state")
        assert proc.returncode == 0, f"{argv}: {proc.stderr}"
        assert "Your agent runs these" in proc.stdout, f"{argv}: {proc.stdout}"

    # Per-command help still reaches argparse even with leading global flags
    proc_run = _run_ctx_raw(tmp_path, "--wire", "cx1", "run", "--help", state_dir=tmp_path / "state")
    assert proc_run.returncode == 0, proc_run.stderr
    assert "--passthrough" in proc_run.stdout
    assert "Getting started:" not in proc_run.stdout


def test_mcp_wire_default_overrides_env_and_beats_compact(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text("def compute(x):\n    return x * 2\n", encoding="utf-8")

    # Baseline: CTX_WIRE=cx1 with no --wire flag produces CX1/1.
    proc_env, by_id_env = _mcp_pack_call(
        repo,
        ["mcp", "--workspace", str(repo)],
        env_extra={"CTX_WIRE": "cx1"},
    )
    assert proc_env.returncode == 0, proc_env.stderr
    assert is_cx1(by_id_env[2]["result"]["content"][0]["text"])

    # Explicit --wire default overrides CTX_WIRE=cx1 (both trailing and leading).
    for cli_args in (
        ["mcp", "--workspace", str(repo), "--wire", "default"],
        ["mcp", "--workspace", str(repo), "--wire=default"],
        ["--wire", "default", "--workspace", str(repo), "mcp"],
        # Explicit --wire default also beats --compact regardless of order.
        ["mcp", "--workspace", str(repo), "--wire", "default", "--compact"],
        ["mcp", "--workspace", str(repo), "--compact", "--wire", "default"],
        ["--wire", "default", "--workspace", str(repo), "mcp", "--compact"],
        ["--compact", "--workspace", str(repo), "mcp", "--wire", "default"],
    ):
        proc, by_id = _mcp_pack_call(repo, cli_args, env_extra={"CTX_WIRE": "cx1"})
        assert proc.returncode == 0, f"{cli_args}: {proc.stderr}"
        assert by_id[2]["result"]["isError"] is False, f"{cli_args}: {by_id[2]}"
        pack_text = by_id[2]["result"]["content"][0]["text"]
        assert not is_cx1(pack_text), f"{cli_args}: expected JSON, got CX1:\n{pack_text}"
        parsed = json.loads(pack_text)
        assert parsed["task"] == "compute"


def test_cli_invalid_ctx_wire_exits_2_cleanly_without_debug_hint(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")

    # Invalid CTX_WIRE on CLI slow path exits 2 with clean `ctx: ...` error and no CTX_DEBUG hint.
    for cmd in (["doctor", "--json"], ["gain", "--json"], ["map"]):
        proc = _run_ctx(repo, *cmd, env_extra={"CTX_WIRE": "bogus"})
        assert proc.returncode == 2, f"{cmd}: rc={proc.returncode} stderr={proc.stderr!r}"
        assert "ctx: unknown CTX_WIRE 'bogus'" in proc.stderr, proc.stderr
        assert "CTX_DEBUG" not in proc.stderr, proc.stderr
        assert "Traceback" not in proc.stderr, proc.stderr

    # Invalid CTX_WIRE on `ctx mcp` fast path also exits 2 cleanly.
    proc_mcp = _run_ctx_raw(
        repo,
        "mcp",
        "--workspace",
        str(repo),
        env_extra={"CTX_WIRE": "bogus"},
        stdin_text="",
        state_dir=tmp_path / "state",
    )
    assert proc_mcp.returncode == 2, proc_mcp.stderr
    assert "ctx: unknown CTX_WIRE 'bogus'" in proc_mcp.stderr
    assert "CTX_DEBUG" not in proc_mcp.stderr

    # Explicit --wire default overrides even an invalid CTX_WIRE env var.
    proc_override = _run_ctx(repo, "gain", "--json", "--wire", "default", env_extra={"CTX_WIRE": "bogus"})
    assert proc_override.returncode == 0, proc_override.stderr
    assert json.loads(proc_override.stdout)["schema"] == "ctx.gain/v1"

