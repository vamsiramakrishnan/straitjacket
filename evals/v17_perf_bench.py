"""Local microbenchmark suite verifying v1.7.0 latency and zero-hop improvements.

Measures N=10 samples (after warmups) across:
  1. In-process PostToolUse Read latency (Unit 1: no fsync + cached StoreLocation)
  2. Cold `ctx` CLI subprocess vs warm `ctx-client` -> `ctx daemon` for:
       - `run --passthrough --shell -- printf 'hi\\n'`
       - `search run:<id>#stdout ...`
       - `get run:<id>#stdout --lines ...`
  3. 800-row `json/v1` exact aggregate digest latency and completeness proof
  4. Real `pyright-langserver` SessionStart warmup + first-Grep snippet card + pipelined caller delta
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ctx import hook, lsp
from ctx.digest import digest_output
from ctx.store import Store
from ctx.workspace import resolve_workspace

REPO = Path(__file__).resolve().parent.parent
CTX_CLIENT = REPO / "native" / "ctx-client" / "target" / "release" / "ctx-client"


@dataclass
class BenchRow:
    name: str
    samples: int
    p50_ms: float
    p95_ms: float
    min_ms: float
    max_ms: float
    extra: dict[str, Any]


def _pct(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, round((len(ordered) - 1) * pct))
    return ordered[idx]


def _summarize(name: str, vals_ms: list[float], **extra: Any) -> BenchRow:
    return BenchRow(
        name=name,
        samples=len(vals_ms),
        p50_ms=round(statistics.median(vals_ms), 3),
        p95_ms=round(_pct(vals_ms, 0.95), 3),
        min_ms=round(min(vals_ms), 3),
        max_ms=round(max(vals_ms), 3),
        extra=extra,
    )


def _time_calls(n: int, fn) -> list[float]:
    fn()
    out: list[float] = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t0) * 1000.0)
    return out


def _cleanup_ws_brokers(ws_root: Path) -> None:
    ws_str = str(ws_root.resolve())
    my_pgid = os.getpgrp()
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            parts = [p.decode("utf-8", "replace") for p in (entry / "cmdline").read_bytes().split(b"\x00") if p]
        except OSError:
            continue
        if "ctx.lsp_service" in " ".join(parts) and ws_str in parts:
            try:
                pgid = os.getpgid(pid)
                os.killpg(pgid if pgid != my_pgid else pid, signal.SIGTERM)
            except OSError:
                pass
            for arg in parts:
                if arg.endswith(".sock"):
                    sp = Path(arg)
                    base = sp.with_suffix("")
                    for ext in ("", ".lock", ".pid", ".warm.pid"):
                        (sp if not ext else Path(f"{base}{ext}")).unlink(missing_ok=True)


def run_suite(*, samples: int = 10) -> dict[str, Any]:
    if not CTX_CLIENT.is_file():
        raise RuntimeError(f"Missing compiled native ctx-client at {CTX_CLIENT}")
    py_exe = sys.executable
    ctx_exe = str(Path(py_exe).with_name("ctx"))
    if not Path(ctx_exe).is_file():
        found = shutil.which("ctx")
        if not found:
            raise RuntimeError("Missing `ctx` executable")
        ctx_exe = found

    tmp_base = Path(tempfile.mkdtemp(prefix="v17-perf-"))
    rows: list[BenchRow] = []
    saved_env = os.environ.copy()
    daemon_proc: subprocess.Popen[bytes] | None = None
    sock_path: Path | None = None
    lsp_ws: Path | None = None

    try:
        # 1. In-process PostToolUse Read (Unit 1)
        read_ws = tmp_base / "read_ws"
        read_st = tmp_base / "read_state"
        read_ws.mkdir()
        read_st.mkdir()
        (read_ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
        mod_f = read_ws / "a.py"
        mod_f.write_text("def foo(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
        for k in ("CTX_PRIVATE_LEDGERS_ALL", "CTX_LSP_SERVERS"):
            os.environ.pop(k, None)
        os.environ["CTX_STATE_HOME"] = str(read_st)
        os.environ["CTX_LSP"] = "0"
        read_payload = json.dumps({
            "tool_name": "Read",
            "cwd": str(read_ws),
            "session_id": "perf-read",
            "tool_input": {"file_path": str(mod_f)},
            "tool_response": {
                "type": "text",
                "file": {
                    "filePath": str(mod_f),
                    "content": mod_f.read_text(encoding="utf-8"),
                    "numLines": 2,
                    "startLine": 1,
                    "totalLines": 2,
                },
            },
        })
        vals_read = _time_calls(samples, lambda: hook._run_post_tool_use("claude-code", read_payload, cwd=str(read_ws)))
        rows.append(_summarize("post_tool_use_read_inproc", vals_read, v16_baseline_ms=27.1))

        # 2. Cold CLI subprocess vs warm ctx-client -> ctx daemon (Unit 4)
        cli_ws = tmp_base / "cli_ws"
        cli_st = tmp_base / "cli_state"
        sock_dir = tmp_base / "sockdir"
        cli_ws.mkdir()
        cli_st.mkdir()
        sock_dir.mkdir(mode=0o700)
        sock_path = sock_dir / "v17-perf.sock"
        (cli_ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
        (cli_ws / "noise.py").write_text(
            "for i in range(600):\n"
            "    print(f'PASS case {i:04d} ok padding padding padding padding')\n"
            "print('FAILED TARGET_TOKEN_7Q assertion mismatch')\n",
            encoding="utf-8",
        )
        cli_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", "/tmp"),
            "CTX_STATE_HOME": str(cli_st),
            "CTX_DAEMON_SOCKET": str(sock_path),
            "CTX_PYTHON_BIN": py_exe,
            "CTX_LSP": "0",
        }

        from ctx import daemon

        daemon_proc = subprocess.Popen(
            [py_exe, "-P", "-m", "ctx", "daemon", "serve", "--socket", str(sock_path), "--idle-seconds", "60"],
            env=cli_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                if daemon.request({"op": "ping"}, socket_path=sock_path, timeout=0.5).get("ok"):
                    break
            except (OSError, daemon.DaemonError):
                time.sleep(0.01)

        # Seed one stored noisy run to benchmark get & search
        seed = subprocess.run(
            [ctx_exe, "run", "--passthrough", "--shell", "--", f"{py_exe} noise.py"],
            cwd=str(cli_ws),
            env=cli_env,
            check=True,
            capture_output=True,
            text=True,
        )
        m = re.search(r"run:([0-9a-f]{6,64})", seed.stdout)
        assert m is not None, seed.stdout
        rid = m.group(1)

        def _cold(args: list[str]) -> list[float]:
            return _time_calls(
                samples,
                lambda: subprocess.run(
                    [ctx_exe, *args],
                    cwd=str(cli_ws),
                    env=cli_env,
                    check=True,
                    capture_output=True,
                    text=True,
                ),
            )

        def _warm(args: list[str]) -> list[float]:
            return _time_calls(
                samples,
                lambda: subprocess.run(
                    [str(CTX_CLIENT), "--socket", str(sock_path), *args],
                    cwd=str(cli_ws),
                    env=cli_env,
                    check=True,
                    capture_output=True,
                    text=True,
                ),
            )

        pt_args = ["run", "--passthrough", "--shell", "--", "printf 'hi\\n'"]
        get_args = ["get", f"run:{rid}#stdout", "--lines", "600:601"]
        sr_args = ["search", f"run:{rid}#stdout", "TARGET_TOKEN_7Q"]

        cold_pt = _summarize("cli_run_passthrough_cold", _cold(pt_args))
        warm_pt = _summarize("cli_run_passthrough_daemon", _warm(pt_args), speedup_vs_cold=round(cold_pt.p50_ms / 1.0, 2))
        warm_pt.extra["speedup_vs_cold"] = round(cold_pt.p50_ms / max(0.001, warm_pt.p50_ms), 2)

        cold_get = _summarize("cli_get_cold", _cold(get_args))
        warm_get = _summarize("cli_get_daemon", _warm(get_args))
        warm_get.extra["speedup_vs_cold"] = round(cold_get.p50_ms / max(0.001, warm_get.p50_ms), 2)

        cold_sr = _summarize("cli_search_cold", _cold(sr_args))
        warm_sr = _summarize("cli_search_daemon", _warm(sr_args))
        warm_sr.extra["speedup_vs_cold"] = round(cold_sr.p50_ms / max(0.001, warm_sr.p50_ms), 2)

        rows.extend([cold_pt, warm_pt, cold_get, warm_get, cold_sr, warm_sr])

        # 3. 800-row json/v1 exact aggregate digest (Unit 2)
        json_ws = tmp_base / "json_ws"
        json_st = tmp_base / "json_state"
        json_ws.mkdir()
        json_st.mkdir()
        (json_ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
        os.environ["CTX_STATE_HOME"] = str(json_st)
        ws_j = resolve_workspace(str(json_ws))
        st_j = Store(ws_j.workspace_id, workspace_root=ws_j.root)
        entries = [
            {
                "index": i,
                "package": "nimbus-crypto" if i == 387 else ("zephyr-xml" if i == 694 else f"pkg-{i:04d}"),
                "severity": "critical" if i in (387, 694) else "ok",
                "cve_id": f"CVE-{i}" if i in (387, 694) else None,
            }
            for i in range(800)
        ]
        raw_json = json.dumps({"packages": entries}, indent=2)
        dig_holder: list[str] = []

        def _run_json_dig() -> None:
            dig, _ = digest_output(st_j, ws_j, "Bash", raw_json, argv=["python3", "audit.py"])
            dig_holder.append(dig)

        vals_json = _time_calls(samples, _run_json_dig)
        st_j.close()
        sample_dig = dig_holder[-1]
        rows.append(
            _summarize(
                "json_v1_800row_exact",
                vals_json,
                has_exact_800=("exact, all 800 rows" in sample_dig),
                has_zero_omitted=("2/2 matching/anomalous rows shown, 0 omitted" in sample_dig),
                digest_bytes=len(sample_dig.encode("utf-8")),
                raw_bytes=len(raw_json.encode("utf-8")),
            )
        )

        # 4. Real pyright SessionStart warmup + first Grep snippet card + pipelined edit delta (Unit 3)
        if shutil.which("pyright-langserver"):
            lsp_ws = tmp_base / "lsp_ws"
            lsp_st = tmp_base / "lsp_state"
            (lsp_ws / "src" / "billing").mkdir(parents=True)
            lsp_st.mkdir()
            (lsp_ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
            (lsp_ws / "pyproject.toml").write_text(
                "[tool.pyright]\npythonVersion = '3.12'\ntypeCheckingMode = 'basic'\nextraPaths = ['src']\n",
                encoding="utf-8",
            )
            (lsp_ws / "src" / "__init__.py").write_text("", encoding="utf-8")
            (lsp_ws / "src" / "billing" / "__init__.py").write_text("", encoding="utf-8")
            (lsp_ws / "src" / "billing" / "pricing.py").write_text(
                "def calculate_total(a: int, b: int) -> int:\n    return a + b\n",
                encoding="utf-8",
            )
            for c_idx, name in enumerate(("checkout", "cli", "invoices", "webhooks")):
                (lsp_ws / "src" / "billing" / f"{name}.py").write_text(
                    f"from billing.pricing import calculate_total\n\n"
                    f"def run_{name}() -> int:\n    return calculate_total(100, {c_idx})\n",
                    encoding="utf-8",
                )

            os.environ["CTX_STATE_HOME"] = str(lsp_st)
            os.environ["CTX_LSP"] = "1"
            os.environ["CTX_LSP_IDLE_S"] = "20"

            t_ss0 = time.perf_counter()
            hook._run_session_start("claude-code", json.dumps({"cwd": str(lsp_ws), "session_id": "s-bench"}), cwd=str(lsp_ws))
            ss_ms = (time.perf_counter() - t_ss0) * 1000.0

            warm_start = time.monotonic()
            warm_ready_ms = None
            while time.monotonic() - warm_start < 8.0:
                rep = lsp.semantic_request(lsp_ws, "src/billing/pricing.py", "cached_diagnostics", timeout=0.5, warm_only=True)
                if rep is not None:
                    warm_ready_ms = (time.monotonic() - warm_start) * 1000.0
                    break
                time.sleep(0.05)

            t_gr0 = time.perf_counter()
            grep_out = hook._run_post_tool_use(
                "claude-code",
                json.dumps({
                    "tool_name": "Grep",
                    "cwd": str(lsp_ws),
                    "session_id": "s-bench",
                    "tool_input": {"pattern": "calculate_total"},
                    "tool_response": {
                        "mode": "content",
                        "filenames": ["src/billing/pricing.py"],
                        "content": "src/billing/pricing.py:1:def calculate_total(a: int, b: int) -> int:\n",
                    },
                }),
                cwd=str(lsp_ws),
            )
            first_grep_ms = (time.perf_counter() - t_gr0) * 1000.0
            grep_ctx = json.loads(grep_out).get("hookSpecificOutput", {}).get("additionalContext", "")

            old_s = "def calculate_total(a: int, b: int) -> int:"
            new_s = "def calculate_total(a: int, b: int, *, tax: int) -> int:"
            pricing_f = lsp_ws / "src" / "billing" / "pricing.py"
            t_pre0 = time.perf_counter()
            hook._run_pre_tool_use(
                "claude-code",
                json.dumps({
                    "tool_name": "Edit",
                    "cwd": str(lsp_ws),
                    "session_id": "s-bench",
                    "tool_input": {"file_path": str(pricing_f), "old_string": old_s, "new_string": new_s},
                }),
                cwd=str(lsp_ws),
            )
            pre_edit_ms = (time.perf_counter() - t_pre0) * 1000.0
            pricing_f.write_text(pricing_f.read_text(encoding="utf-8").replace(old_s, new_s, 1), encoding="utf-8")
            t_post0 = time.perf_counter()
            post_edit_out = hook._run_post_tool_use(
                "claude-code",
                json.dumps({
                    "tool_name": "Edit",
                    "cwd": str(lsp_ws),
                    "session_id": "s-bench",
                    "tool_input": {"file_path": str(pricing_f), "old_string": old_s, "new_string": new_s},
                    "tool_response": {"filePath": str(pricing_f)},
                }),
                cwd=str(lsp_ws),
            )
            post_edit_ms = (time.perf_counter() - t_post0) * 1000.0
            edit_ctx = json.loads(post_edit_out).get("hookSpecificOutput", {}).get("additionalContext", "")

            rows.append(
                _summarize(
                    "pyright_session_warm_and_edit_delta",
                    [post_edit_ms],
                    session_start_ms=round(ss_ms, 2),
                    broker_ready_ms=round(warm_ready_ms, 2) if warm_ready_ms is not None else None,
                    first_grep_ms=round(first_grep_ms, 2),
                    first_grep_has_lsp="[ctx lsp:" in grep_ctx,
                    first_grep_has_snippet="return calculate_total(100," in grep_ctx,
                    first_grep_card_bytes=len(grep_ctx.encode("utf-8")),
                    pre_edit_ms=round(pre_edit_ms, 2),
                    post_edit_delta_ms=round(post_edit_ms, 2),
                    caller_impact_detected="caller impact (4 file(s))" in edit_ctx,
                )
            )
    finally:
        if sock_path is not None:
            try:
                from ctx import daemon as _d

                _d.stop_daemon(socket_path=sock_path)
            except (OSError, RuntimeError):
                pass
        if daemon_proc is not None and daemon_proc.poll() is None:
            try:
                daemon_proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                daemon_proc.terminate()
        if lsp_ws is not None:
            _cleanup_ws_brokers(lsp_ws)
        os.environ.clear()
        os.environ.update(saved_env)
        shutil.rmtree(tmp_base, ignore_errors=True)

    return {
        "meta": {
            "date": "2026-12-10",
            "python_version": sys.version.split()[0],
            "samples": samples,
            "pyright_path": shutil.which("pyright-langserver"),
        },
        "rows": [asdict(r) for r in rows],
    }


def render_markdown(payload: dict[str, Any]) -> str:
    meta = payload["meta"]
    lines = [
        "# Straitjacket v1.7.0 Local Microbenchmark",
        "",
        f"- **Date**: {meta['date']}",
        f"- **Samples per op**: {meta['samples']} (after warmups)",
        f"- **Python**: {meta['python_version']}",
        f"- **LSP**: `{meta['pyright_path'] or 'unavailable'}`",
        "",
        "| Operation | p50 (ms) | p95 (ms) | min–max (ms) | Details |",
        "| --- | ---: | ---: | ---: | --- |",
    ]
    for r in payload["rows"]:
        det = ", ".join(f"{k}={v}" for k, v in r["extra"].items())
        lines.append(
            f"| `{r['name']}` | {r['p50_ms']:.3f} | {r['p95_ms']:.3f} | {r['min_ms']:.2f}–{r['max_ms']:.2f} | {det} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run local v1.7.0 microbenchmarks")
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--json", default="evals/v17-perf-2026-12-10.json")
    parser.add_argument("--markdown", default="evals/v17-perf-2026-12-10.md")
    args = parser.parse_args(argv)

    payload = run_suite(samples=max(3, args.samples))
    md = render_markdown(payload)
    Path(args.json).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    Path(args.markdown).write_text(md + "\n", encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
