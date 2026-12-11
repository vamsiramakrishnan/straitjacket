"""Paired live A/B benchmark: naive vs Straitjacket v1.6.0 on Google Antigravity SDK.

Both arms use the exact same underlying model (default ``gemini-4-hydrogen`` when
``--model`` is omitted), disable built-in filesystem/shell/web/subagent tools so
every model action flows through identical metered tool functions:

  - ``shell(command)``
  - ``read_code(path, start_line=1, end_line=200)``
  - ``grep_code(pattern, path=".")``
  - ``edit_code(path, old_text, new_text)``
  - ``ctx_query(command)``  (Straitjacket arm only: read-only ``ctx`` retrieval)

In the ``sj`` arm:
  - ``shell`` executes each command ONCE via ``ctx run --passthrough --shell -- <cmd>``
    and computes ``raw_tool_bytes`` directly from the recorded manifest streams in
    ``Store`` (never re-running commands).
  - ``read_code``, ``grep_code``, and ``edit_code`` run Straitjacket's live
    ``claude-code``-dialect PreToolUse/PostToolUse hooks (preserving ``additionalContext``
    such as ``[ctx lsp: ...]``, read-diff dedup, and post-edit diagnostic/caller deltas)
    with ``CTX_STATE_HOME`` isolated per arm and real ``pyright-langserver``.

Security: NEVER logs or records ``GEMINI_API_KEY`` or any credentials.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# Fail cleanly if run outside the Antigravity SDK venv.
from google.antigravity import (
    Agent,
    BuiltinTools,
    CapabilitiesConfig,
    LocalAgentConfig,
    models,
    policy,
    types,
)

from ctx import hook
from ctx.pricing import cost_usd
from ctx.store import Store
from ctx.workspace import resolve_workspace

CTX_READONLY_VERBS = frozenset({"get", "search", "stats", "diff", "map", "code", "graph"})
RUN_HANDLE_RE = re.compile(r"\b(?:ctx\s+)?run:([0-9a-f]{6,64})\b")

# Env vars stripped so host workspace state/private ledgers never leak into eval arms.
_STRIP_ENV_VARS = (
    "CTX_PRIVATE_LEDGERS_ALL",
    "CTX_LSP",
    "CTX_LSP_REUSE",
    "CTX_LSP_SERVERS",
    "CTX_EXPLORATION_LSP",
    "CTX_EXPLORE_LSP_BUDGET_MS",
    "CTX_POST_EDIT_DIAGNOSTICS",
    "CTX_READ_DIFF_DEDUP",
)

# Critical CVEs embedded inside the large JSON dependency audit (json_audit scenario).
_JSON_CRITICAL_TRUTH = [
    {
        "cve_id": "CVE-2026-41092",
        "package": "nimbus-crypto",
        "remediation_version": "4.12.3",
    },
    {
        "cve_id": "CVE-2026-50817",
        "package": "zephyr-xml",
        "remediation_version": "2.9.1",
    },
]


@dataclass
class ToolCallRecord:
    tool: str
    raw_bytes: int
    delivered_bytes: int
    note: str = ""
    latency_ms: float = 0.0


@dataclass
class Meter:
    raw_tool_bytes: int = 0
    delivered_tool_bytes: int = 0
    shell_calls: int = 0
    read_calls: int = 0
    grep_calls: int = 0
    edit_calls: int = 0
    ctx_query_calls: int = 0
    digest_hits: int = 0
    passthrough_hits: int = 0
    lsp_cards_emitted: int = 0
    edit_delta_notes_emitted: int = 0
    read_dedup_notes_emitted: int = 0
    calls: list[ToolCallRecord] = field(default_factory=list)

    def record(
        self,
        tool: str,
        raw_bytes: int,
        delivered_bytes: int,
        *,
        note: str = "",
        latency_ms: float = 0.0,
    ) -> None:
        self.raw_tool_bytes += max(0, int(raw_bytes))
        self.delivered_tool_bytes += max(0, int(delivered_bytes))
        if tool == "shell":
            self.shell_calls += 1
        elif tool == "read_code":
            self.read_calls += 1
        elif tool == "grep_code":
            self.grep_calls += 1
        elif tool == "edit_code":
            self.edit_calls += 1
        elif tool == "ctx_query":
            self.ctx_query_calls += 1
        self.calls.append(
            ToolCallRecord(
                tool=tool,
                raw_bytes=max(0, int(raw_bytes)),
                delivered_bytes=max(0, int(delivered_bytes)),
                note=note,
                latency_ms=round(latency_ms, 2),
            )
        )


def _ctx_bin() -> str:
    cand = Path(sys.executable).with_name("ctx")
    if cand.is_file():
        return str(cand)
    found = shutil.which("ctx")
    if found:
        return found
    raise FileNotFoundError("Could not locate `ctx` executable in current environment")


def _safe_resolve(ws_root: Path, raw_path: str) -> Path:
    root_res = ws_root.resolve()
    p = Path(raw_path)
    target = (root_res / p).resolve() if not p.is_absolute() else p.resolve()
    if target != root_res and root_res not in target.parents:
        raise ValueError(f"Path {raw_path!r} escapes workspace root")
    return target


@contextmanager
def _arm_env_ctx(arm_env: dict[str, str]):
    saved = os.environ.copy()
    try:
        for key in _STRIP_ENV_VARS:
            os.environ.pop(key, None)
        os.environ.update(arm_env)
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _lsp_sock_dir() -> Path:
    return Path(tempfile.gettempdir()) / f"ctx-lsp-{os.getuid()}"


def _snapshot_lsp_pids() -> set[Path]:
    d = _lsp_sock_dir()
    if not d.is_dir():
        return set()
    return set(d.glob("*.pid"))


def _cleanup_new_lsp_brokers(ws_root: Path, before_pids: set[Path]) -> int:
    """Terminate only LSP broker processes spawned inside ``ws_root`` during an arm."""
    d = _lsp_sock_dir()
    ws_str = str(ws_root.resolve())
    my_pgid = os.getpgrp()
    targets: dict[int, list[Path]] = {}

    if d.is_dir():
        for pid_file in sorted(d.glob("*.pid")):
            if pid_file in before_pids:
                continue
            try:
                pid = int(pid_file.read_text(encoding="utf-8").strip())
                cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode(
                    "utf-8", "replace"
                )
            except (OSError, ValueError):
                pid_file.unlink(missing_ok=True)
                continue
            if ws_str not in cmdline:
                continue
            stem = pid_file.name
            base = stem[: -len(".warm.pid")] if stem.endswith(".warm.pid") else stem[: -len(".pid")]
            targets.setdefault(pid, []).extend(d / f"{base}{s}" for s in (".sock", ".pid", ".warm.pid", ".lock"))

    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                raw_cmd = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            parts = [p.decode("utf-8", "replace") for p in raw_cmd.split(b"\x00") if p]
            joined = " ".join(parts)
            if "ctx.lsp_service" in joined and ws_str in parts:
                files = targets.setdefault(pid, [])
                for arg in parts:
                    if arg.endswith(".sock"):
                        sock_p = Path(arg)
                        base_p = sock_p.with_suffix("")
                        files.extend(
                            [sock_p, Path(f"{base_p}.pid"), Path(f"{base_p}.warm.pid"), Path(f"{base_p}.lock")]
                        )

    killed = 0
    for pid, cleanup_paths in targets.items():
        try:
            pgid = os.getpgid(pid)
            use_pg = pgid != my_pgid
        except OSError:
            pgid = pid
            use_pg = False
        try:
            if use_pg:
                os.killpg(pgid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.05)
            else:
                if use_pg:
                    os.killpg(pgid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
            killed += 1
        except OSError:
            pass
        for path in cleanup_paths:
            path.unlink(missing_ok=True)
    return killed


def _run_hook_inproc(
    stage: str,
    payload: dict[str, Any],
    *,
    ws_root: Path,
    arm_env: dict[str, str],
) -> dict[str, Any]:
    raw_in = json.dumps(payload)
    with _arm_env_ctx(arm_env):
        if stage == "pre":
            out = hook._run_pre_tool_use("claude-code", raw_in, cwd=str(ws_root))
        elif stage == "post":
            out = hook._run_post_tool_use("claude-code", raw_in, cwd=str(ws_root))
        else:
            raise ValueError(f"Unsupported hook stage: {stage}")
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if not lines:
        return {}
    try:
        parsed = json.loads(lines[-1])
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _read_tool_response_shape(path: Path, text: str, *, start: int, total: int) -> dict[str, Any]:
    lines = text.splitlines()
    return {
        "type": "text",
        "file": {
            "filePath": str(path),
            "content": text,
            "numLines": max(1, len(lines)),
            "startLine": start,
            "totalLines": max(1, total),
        },
    }


def _snapshot_run_ids(ws_root: Path, arm_env: dict[str, str]) -> set[str]:
    with _arm_env_ctx(arm_env):
        try:
            ws = resolve_workspace(str(ws_root))
            store = Store(ws.workspace_id, workspace_root=ws.root)
            try:
                rows = store.db.execute("SELECT id FROM objects WHERE kind='run'").fetchall()
                return {str(r[0]) for r in rows}
            finally:
                store.close()
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            return set()


def _resolve_raw_run_bytes(
    ws_root: Path,
    arm_env: dict[str, str],
    stdout_text: str,
    before_ids: set[str],
) -> int | None:
    """Resolve raw stream byte count from Store for the run just executed (zero re-runs)."""
    with _arm_env_ctx(arm_env):
        try:
            ws = resolve_workspace(str(ws_root))
            store = Store(ws.workspace_id, workspace_root=ws.root)
            try:
                run_id: str | None = None
                matches = list(RUN_HANDLE_RE.finditer(stdout_text))
                if matches:
                    short = matches[-1].group(1)
                    try:
                        run_id = store.resolve_id(short, kinds=("run",))
                    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error):
                        run_id = None
                if run_id is None:
                    rows = store.db.execute(
                        "SELECT id FROM objects WHERE kind='run' ORDER BY created_at DESC LIMIT 10"
                    ).fetchall()
                    for (cand,) in rows:
                        if str(cand) not in before_ids:
                            run_id = str(cand)
                            break
                if run_id is None:
                    return None
                manifest = store.get_manifest(run_id)
                streams = manifest.get("streams") or {}
                return sum(int(s.get("bytes", 0)) for s in streams.values() if isinstance(s, dict))
            finally:
                store.close()
        except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error):
            return None


def make_tools(
    *,
    arm: str,
    ws_root: Path,
    arm_env: dict[str, str],
    session_id: str,
    meter: Meter,
    ctx_bin: str,
) -> list[Callable[..., Any]]:
    is_sj = arm == "sj"

    def shell(command: str) -> str:
        """Execute a bash command inside the repository workspace and return stdout/stderr + exit code."""
        t0 = time.monotonic()
        if not is_sj:
            proc_env = os.environ.copy()
            for key in _STRIP_ENV_VARS:
                proc_env.pop(key, None)
            proc = subprocess.run(
                ["/bin/bash", "-lc", command],
                cwd=str(ws_root),
                check=False,
                capture_output=True,
                text=True,
                timeout=90,
                env=proc_env,
            )
            combined = proc.stdout + proc.stderr
            body = f"exit {proc.returncode}\n{combined}"
            raw_b = len(combined.encode("utf-8", "replace"))
            del_b = len(body.encode("utf-8", "replace"))
            meter.record(
                "shell",
                raw_b,
                del_b,
                note=f"exit={proc.returncode}",
                latency_ms=(time.monotonic() - t0) * 1000,
            )
            return body

        # Straitjacket arm: execute ONCE via `ctx run --passthrough --shell`
        before_ids = _snapshot_run_ids(ws_root, arm_env)
        proc_env = os.environ.copy()
        for key in _STRIP_ENV_VARS:
            proc_env.pop(key, None)
        proc_env.update(arm_env)
        proc = subprocess.run(
            [ctx_bin, "run", "--passthrough", "--shell", "--", command],
            cwd=str(ws_root),
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
            env=proc_env,
        )
        emitted = proc.stdout
        if proc.stderr.strip():
            emitted = emitted + ("\n" if emitted and not emitted.endswith("\n") else "") + proc.stderr
        body = f"exit {proc.returncode}\n{emitted}"
        del_b = len(body.encode("utf-8", "replace"))
        raw_streams = _resolve_raw_run_bytes(ws_root, arm_env, emitted, before_ids)
        raw_b = raw_streams if raw_streams is not None else len(emitted.encode("utf-8", "replace"))
        if re.search(r"\[ctx run:[0-9a-f]+\s+profile=", emitted):
            meter.digest_hits += 1
            note = f"digest exit={proc.returncode}"
        elif re.search(r"\[ctx run:[0-9a-f]+\s+·\s+exit\s+", emitted):
            meter.passthrough_hits += 1
            note = f"passthrough exit={proc.returncode}"
        elif raw_b > del_b:
            meter.digest_hits += 1
            note = f"digest exit={proc.returncode}"
        else:
            note = f"run exit={proc.returncode}"
        meter.record(
            "shell",
            raw_b,
            del_b,
            note=note,
            latency_ms=(time.monotonic() - t0) * 1000,
        )
        return body

    def read_code(path: str, start_line: int = 1, end_line: int = 250) -> str:
        """Read 1-indexed line range [start_line, end_line] from a file inside the workspace."""
        t0 = time.monotonic()
        try:
            target = _safe_resolve(ws_root, path)
        except ValueError as exc:
            return f"Error: {exc}"
        if not target.is_file():
            return f"Error: file not found: {path}"
        text = target.read_text(encoding="utf-8", errors="replace")
        all_lines = text.splitlines()
        total = len(all_lines)
        s = max(1, int(start_line))
        e = max(s, int(end_line))
        sliced = all_lines[s - 1 : e]
        slice_plain = "\n".join(sliced)
        numbered = "\n".join(f"{s + idx}:{line}" for idx, line in enumerate(sliced))
        raw_b = len(numbered.encode("utf-8", "replace"))
        if not is_sj:
            meter.record(
                "read_code",
                raw_b,
                raw_b,
                note=f"{path}:{s}-{e}",
                latency_ms=(time.monotonic() - t0) * 1000,
            )
            return numbered

        payload = {
            "tool_name": "Read",
            "cwd": str(ws_root),
            "session_id": session_id,
            "tool_input": {"file_path": str(target), "offset": s, "limit": e - s + 1},
            "tool_response": _read_tool_response_shape(target, slice_plain, start=s, total=total),
        }
        res = _run_hook_inproc("post", payload, ws_root=ws_root, arm_env=arm_env)
        hso = res.get("hookSpecificOutput") if isinstance(res.get("hookSpecificOutput"), dict) else {}
        body = numbered
        updated = hso.get("updatedToolOutput")
        if isinstance(updated, dict):
            file_obj = updated.get("file")
            if isinstance(file_obj, dict) and isinstance(file_obj.get("content"), str):
                body = file_obj["content"]
            else:
                body = json.dumps(updated, indent=2)
        elif isinstance(updated, str):
            body = updated
        ctx_note = hso.get("additionalContext")
        note_parts = [f"{path}:{s}-{e}"]
        if isinstance(ctx_note, str) and ctx_note.strip():
            body = f"{body}\n{ctx_note}"
            if "[ctx lsp:" in ctx_note:
                meter.lsp_cards_emitted += ctx_note.count("[ctx lsp:")
                note_parts.append("lsp")
            if "read-delta" in ctx_note.lower() or "unchanged" in ctx_note.lower() or "[ctx diff" in ctx_note.lower():
                meter.read_dedup_notes_emitted += 1
                note_parts.append("read_dedup")
        del_b = len(body.encode("utf-8", "replace"))
        meter.record(
            "read_code",
            raw_b,
            del_b,
            note=" ".join(note_parts),
            latency_ms=(time.monotonic() - t0) * 1000,
        )
        return body

    def grep_code(pattern: str, path: str = ".") -> str:
        """Search workspace files using ripgrep (-n) for pattern under relative path."""
        t0 = time.monotonic()
        try:
            target = _safe_resolve(ws_root, path)
        except ValueError as exc:
            return f"Error: {exc}"
        proc = subprocess.run(
            ["rg", "-n", "--no-heading", "--color", "never", pattern, str(target)],
            cwd=str(ws_root),
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode not in (0, 1):
            err = proc.stderr.strip() or f"rg failed with code {proc.returncode}"
            return f"Error: {err}"
        # Normalize paths to workspace-relative so output matches native grep shape.
        ws_prefix = str(ws_root.resolve()) + "/"
        rel_lines: list[str] = []
        filenames: list[str] = []
        seen_files: set[str] = set()
        for line in proc.stdout.splitlines():
            norm = line.replace(ws_prefix, "")
            rel_lines.append(norm)
            parts = norm.split(":", 2)
            if len(parts) >= 2:
                f = parts[0]
                if f not in seen_files:
                    seen_files.add(f)
                    filenames.append(f)
        raw_text = "\n".join(rel_lines) if rel_lines else "(no matches)"
        raw_b = len(raw_text.encode("utf-8", "replace"))
        if not is_sj or not rel_lines:
            meter.record(
                "grep_code",
                raw_b,
                raw_b,
                note=f"hits={len(rel_lines)}",
                latency_ms=(time.monotonic() - t0) * 1000,
            )
            return raw_text

        payload = {
            "tool_name": "Grep",
            "cwd": str(ws_root),
            "session_id": session_id,
            "tool_input": {"pattern": pattern, "path": str(target)},
            "tool_response": {
                "mode": "content",
                "filenames": filenames,
                "content": raw_text,
            },
        }
        res = _run_hook_inproc("post", payload, ws_root=ws_root, arm_env=arm_env)
        hso = res.get("hookSpecificOutput") if isinstance(res.get("hookSpecificOutput"), dict) else {}
        body = raw_text
        updated = hso.get("updatedToolOutput")
        if isinstance(updated, dict):
            if isinstance(updated.get("content"), str):
                body = updated["content"]
            else:
                body = json.dumps(updated, indent=2)
        elif isinstance(updated, str):
            body = updated
        ctx_note = hso.get("additionalContext")
        note_parts = [f"hits={len(rel_lines)}"]
        if isinstance(ctx_note, str) and ctx_note.strip():
            body = f"{body}\n{ctx_note}"
            if "[ctx lsp:" in ctx_note:
                meter.lsp_cards_emitted += ctx_note.count("[ctx lsp:")
                note_parts.append("lsp")
        del_b = len(body.encode("utf-8", "replace"))
        meter.record(
            "grep_code",
            raw_b,
            del_b,
            note=" ".join(note_parts),
            latency_ms=(time.monotonic() - t0) * 1000,
        )
        return body

    def edit_code(path: str, old_text: str, new_text: str) -> str:
        """Replace one exact occurrence of old_text with new_text in a workspace file."""
        t0 = time.monotonic()
        try:
            target = _safe_resolve(ws_root, path)
        except ValueError as exc:
            return f"Error: {exc}"
        if not target.is_file():
            return f"Error: file not found: {path}"
        current = target.read_text(encoding="utf-8")
        count = current.count(old_text)
        if count == 0:
            return f"Error: old_text not found in {path}"
        if count > 1:
            return f"Error: old_text matched {count} times in {path}; supply a unique snippet"

        if is_sj:
            pre_payload = {
                "tool_name": "Edit",
                "cwd": str(ws_root),
                "session_id": session_id,
                "tool_input": {
                    "file_path": str(target),
                    "old_string": old_text,
                    "new_string": new_text,
                },
            }
            _run_hook_inproc("pre", pre_payload, ws_root=ws_root, arm_env=arm_env)

        updated_content = current.replace(old_text, new_text, 1)
        target.write_text(updated_content, encoding="utf-8")
        base_msg = f"Updated {path}"
        raw_b = len(base_msg.encode("utf-8"))
        if not is_sj:
            meter.record(
                "edit_code",
                raw_b,
                raw_b,
                note=path,
                latency_ms=(time.monotonic() - t0) * 1000,
            )
            return base_msg

        post_payload = {
            "tool_name": "Edit",
            "cwd": str(ws_root),
            "session_id": session_id,
            "tool_input": {
                "file_path": str(target),
                "old_string": old_text,
                "new_string": new_text,
            },
            "tool_response": {"filePath": str(target)},
        }
        res = _run_hook_inproc("post", post_payload, ws_root=ws_root, arm_env=arm_env)
        hso = res.get("hookSpecificOutput") if isinstance(res.get("hookSpecificOutput"), dict) else {}
        ctx_note = hso.get("additionalContext")
        out = base_msg
        note = path
        if isinstance(ctx_note, str) and ctx_note.strip():
            out = f"{base_msg}\n{ctx_note}"
            meter.edit_delta_notes_emitted += 1
            note = f"{path} edit_delta"
        del_b = len(out.encode("utf-8"))
        meter.record(
            "edit_code",
            raw_b,
            del_b,
            note=note,
            latency_ms=(time.monotonic() - t0) * 1000,
        )
        return out

    def ctx_query(command: str) -> str:
        """Run a read-only Straitjacket query (get, search, stats, diff, map, code, graph)."""
        t0 = time.monotonic()
        try:
            parts = shlex.split(command.strip())
        except ValueError as exc:
            return f"Error parsing ctx_query command: {exc}"
        if parts and parts[0] == "ctx":
            parts = parts[1:]
        if not parts:
            return "Error: empty ctx_query command"
        verb = parts[0]
        if verb not in CTX_READONLY_VERBS:
            return f"Error: verb {verb!r} is not permitted in ctx_query (allowed: {sorted(CTX_READONLY_VERBS)})"
        proc_env = os.environ.copy()
        for key in _STRIP_ENV_VARS:
            proc_env.pop(key, None)
        proc_env.update(arm_env)
        proc = subprocess.run(
            [ctx_bin, *parts],
            cwd=str(ws_root),
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
            env=proc_env,
        )
        out = f"exit {proc.returncode}\n{proc.stdout}{proc.stderr}"
        b = len(out.encode("utf-8", "replace"))
        meter.record(
            "ctx_query",
            b,
            b,
            note=verb,
            latency_ms=(time.monotonic() - t0) * 1000,
        )
        return out

    tools: list[Callable[..., Any]] = [shell, read_code, grep_code, edit_code]
    if is_sj:
        tools.append(ctx_query)
    return tools


# ---------------------------------------------------------------------------
# Fixtures & deterministic graders for the 4 paired scenarios
# ---------------------------------------------------------------------------


def _init_git(ws: Path) -> None:
    (ws / "ctx.toml").write_text("version = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=str(ws), check=True)
    subprocess.run(["git", "config", "user.email", "eval@example.com"], cwd=str(ws), check=True)
    subprocess.run(["git", "config", "user.name", "Eval Harness"], cwd=str(ws), check=True)


def _setup_quiet_flood(ws: Path) -> None:
    (ws / "src" / "app").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    (ws / "src" / "__init__.py").write_text("", encoding="utf-8")
    (ws / "src" / "app" / "__init__.py").write_text("", encoding="utf-8")
    (ws / "src" / "app" / "router.py").write_text(
        '''"""Service pool routing logic."""


def select_backend(route_key: str, *, mode: str = "fast") -> str:
    """Choose backend pool for a normalized route key."""
    if not route_key:
        raise ValueError("route_key must not be empty")
    if mode == "canary":
        # Bug: mistakenly routes canary traffic to legacy-pool instead of canary-pool.
        return "legacy-pool"
    if mode == "strict":
        return "strict-pool"
    if route_key.startswith("internal."):
        return "internal-pool"
    return "fast-pool"
''',
        encoding="utf-8",
    )
    (ws / "tests" / "run_checks.py").write_text(
        '''"""Verbose test suite emitting ~115 KB of passing trace lines and one buried failure."""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from app.router import select_backend  # noqa: E402


def main() -> int:
    total = 1500
    failures: list[str] = []
    for i in range(total):
        route = f"svc.endpoint.{i:04d}" if i % 3 else f"internal.svc.{i:04d}"
        if i == 1142:
            got = select_backend("payments.checkout", mode="canary")
            exp = "canary-pool"
            if got != exp:
                failures.append(
                    f"FAILED tests/test_router.py::test_canary_routing - "
                    f"AssertionError [ERR_CANARY_POOL_7X]: expected {exp!r}, got {got!r} "
                    f"in src/app/router.py:select_backend"
                )
                print(failures[-1])
                continue
        expected = "internal-pool" if route.startswith("internal.") else "fast-pool"
        got = select_backend(route, mode="fast")
        assert got == expected
        print(f"PASSED tests/test_router.py::test_route_matrix[{i:04d}/{route}] -> {got} (latency=0.12ms)")

    print("-" * 60)
    if failures:
        print(f"1 failed, {total - 1} passed in 0.42s")
        return 1
    print(f"{total} passed in 0.39s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
''',
        encoding="utf-8",
    )
    _init_git(ws)


def _grade_quiet_flood(ws: Path, _final_text: str) -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, "tests/run_checks.py"],
        cwd=str(ws),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode != 0:
        return False, f"tests/run_checks.py exited {proc.returncode}"
    # Verify actual runtime behavior independently.
    check = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; sys.path.insert(0, 'src'); "
                "from app.router import select_backend; "
                "assert select_backend('payments.checkout', mode='canary') == 'canary-pool'; "
                "assert select_backend('internal.x') == 'internal-pool'; "
                "assert select_backend('public.x') == 'fast-pool'"
            ),
        ],
        cwd=str(ws),
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if check.returncode != 0:
        return False, f"router contract check failed: {check.stderr.strip()}"
    return True, "tests/run_checks.py exited 0 and canary routing verified"


def _setup_json_audit(ws: Path) -> None:
    (ws / "artifacts").mkdir(parents=True)
    (ws / "scripts").mkdir(parents=True)
    entries = []
    for idx in range(800):
        if idx == 387:
            entries.append(
                {
                    "index": idx,
                    "package": "nimbus-crypto",
                    "installed_version": "4.11.0",
                    "severity": "critical",
                    "cve_id": "CVE-2026-41092",
                    "remediation_version": "4.12.3",
                    "advisory": "Nonce reuse under deterministic ECDSA signing path",
                }
            )
        elif idx == 694:
            entries.append(
                {
                    "index": idx,
                    "package": "zephyr-xml",
                    "installed_version": "2.8.4",
                    "severity": "critical",
                    "cve_id": "CVE-2026-50817",
                    "remediation_version": "2.9.1",
                    "advisory": "Unbounded external entity expansion in streaming parser",
                }
            )
        else:
            entries.append(
                {
                    "index": idx,
                    "package": f"pkg-clean-{idx:04d}",
                    "installed_version": f"1.{idx % 9}.{idx % 17}",
                    "severity": "ok",
                    "cve_id": None,
                    "remediation_version": None,
                    "advisory": "No known advisories in pinned constraint set",
                }
            )
    doc = {
        "schema_version": "2.1",
        "generated_at": "2026-12-10T00:00:00Z",
        "total_scanned": len(entries),
        "packages": entries,
    }
    (ws / "artifacts" / "dependency_audit.json").write_text(
        json.dumps(doc, indent=2),
        encoding="utf-8",
    )
    (ws / "scripts" / "emit_audit.py").write_text(
        '''"""Emit the dependency audit JSON report on stdout."""
import pathlib
root = pathlib.Path(__file__).resolve().parents[1]
print((root / "artifacts" / "dependency_audit.json").read_text(encoding="utf-8"))
''',
        encoding="utf-8",
    )
    _init_git(ws)


def _grade_json_audit(_ws: Path, final_text: str) -> tuple[bool, str]:
    text = final_text.strip()
    if "```" in text:
        blocks = re.findall(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL)
        if blocks:
            text = blocks[-1].strip()
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end <= start:
        return False, "Final response did not contain a JSON array"
    try:
        parsed = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        return False, f"Invalid JSON in final response: {exc}"
    if not isinstance(parsed, list):
        return False, f"Expected JSON list, got {type(parsed).__name__}"
    norm = sorted(
        (
            {
                "cve_id": str(item.get("cve_id", "")),
                "package": str(item.get("package", "")),
                "remediation_version": str(item.get("remediation_version", "")),
            }
            for item in parsed
            if isinstance(item, dict)
        ),
        key=lambda x: x["package"],
    )
    if norm != _JSON_CRITICAL_TRUTH:
        return False, f"Mismatch: got {norm}, expected {_JSON_CRITICAL_TRUTH}"
    return True, "Extracted exact 2 critical CVE findings"


def _setup_lsp_refactor(ws: Path) -> None:
    (ws / "src" / "billing").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    (ws / "notes").mkdir(parents=True)
    (ws / "pyproject.toml").write_text(
        '''[project]
name = "billing-eval"
version = "0.1.0"

[tool.pyright]
pythonVersion = "3.12"
typeCheckingMode = "basic"
extraPaths = ["src"]
''',
        encoding="utf-8",
    )
    (ws / "src" / "__init__.py").write_text("", encoding="utf-8")
    (ws / "src" / "billing" / "__init__.py").write_text("", encoding="utf-8")
    (ws / "src" / "billing" / "pricing.py").write_text(
        '''"""Core invoice calculation logic."""


def calculate_invoice_total(
    subtotal_cents: int,
    tax_rate_bps: int,
    *,
    currency: str = "USD",
) -> int:
    """Compute final minor units including integer basis-point tax."""
    if currency not in {"USD", "EUR", "GBP"}:
        raise ValueError(f"Unsupported currency: {currency}")
    if subtotal_cents < 0 or tax_rate_bps < 0:
        raise ValueError("Amounts and rates must be non-negative")
    tax_cents = (subtotal_cents * tax_rate_bps + 5_000) // 10_000
    return subtotal_cents + tax_cents
''',
        encoding="utf-8",
    )
    (ws / "src" / "billing" / "checkout.py").write_text(
        '''from billing.pricing import calculate_invoice_total


def finalize_checkout(subtotal_cents: int, tax_rate_bps: int, *, currency: str = "USD") -> int:
    return calculate_invoice_total(subtotal_cents, tax_rate_bps, currency=currency)
''',
        encoding="utf-8",
    )
    (ws / "src" / "billing" / "invoices.py").write_text(
        '''from billing.pricing import calculate_invoice_total


def render_monthly_total(amount_cents: int, tax_bps: int) -> dict[str, int]:
    due = calculate_invoice_total(amount_cents, tax_bps, currency="USD")
    return {"amount_cents": amount_cents, "total_due_cents": due}
''',
        encoding="utf-8",
    )
    (ws / "src" / "billing" / "webhooks.py").write_text(
        '''from billing.pricing import calculate_invoice_total


def handle_renewal_event(plan_cents: int, region_tax_bps: int, *, currency: str = "EUR") -> int:
    return calculate_invoice_total(plan_cents, region_tax_bps, currency=currency)
''',
        encoding="utf-8",
    )
    (ws / "src" / "billing" / "cli.py").write_text(
        '''from billing.pricing import calculate_invoice_total


def preview_quote(subtotal_cents: int, tax_rate_bps: int) -> str:
    total = calculate_invoice_total(subtotal_cents, tax_rate_bps)
    return f"total={total}"
''',
        encoding="utf-8",
    )
    (ws / "tests" / "test_billing.py").write_text(
        '''"""Billing package caller and pricing verification suite."""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from billing.checkout import finalize_checkout  # noqa: E402
from billing.cli import preview_quote  # noqa: E402
from billing.invoices import render_monthly_total  # noqa: E402
from billing.pricing import calculate_invoice_total  # noqa: E402
from billing.webhooks import handle_renewal_event  # noqa: E402


def main() -> int:
    assert calculate_invoice_total(10_000, 1000) == 11_000
    assert finalize_checkout(20_000, 500) == 21_000
    assert render_monthly_total(10_000, 800)["total_due_cents"] == 10_800
    assert handle_renewal_event(5_000, 2000) == 6_000
    assert preview_quote(10_000, 0) == "total=10000"
    print("5 billing checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
''',
        encoding="utf-8",
    )
    # Distractor documentation/notes files mentioning the symbol name.
    for i in range(25):
        (ws / "notes" / f"audit_{i:02d}.md").write_text(
            f"# Billing note {i}\n"
            f"Historical review of calculate_invoice_total rounding policy (v{i}.0).\n"
            "Legacy references: calculate_invoice_total was introduced in Q1.\n",
            encoding="utf-8",
        )
    _init_git(ws)


def _grade_lsp_refactor(ws: Path, _final_text: str) -> tuple[bool, str]:
    test_proc = subprocess.run(
        [sys.executable, "tests/test_billing.py"],
        cwd=str(ws),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if test_proc.returncode != 0:
        return False, f"tests/test_billing.py exited {test_proc.returncode}: {test_proc.stderr.strip()}"
    contract = subprocess.run(
        [
            sys.executable,
            "-c",
            """import inspect, sys
sys.path.insert(0, 'src')
from billing.pricing import calculate_invoice_total
from billing.checkout import finalize_checkout
from billing.invoices import render_monthly_total
from billing.webhooks import handle_renewal_event
from billing.cli import preview_quote

sig = inspect.signature(calculate_invoice_total)
param = sig.parameters.get('discount_bps')
assert param is not None, 'missing discount_bps parameter'
assert param.kind == inspect.Parameter.KEYWORD_ONLY, 'discount_bps must be keyword-only'
assert param.default is inspect.Parameter.empty, 'discount_bps must be required (no default)'
assert calculate_invoice_total(10_000, 1000, discount_bps=1000) == 9900
assert calculate_invoice_total(10_000, 1000, discount_bps=0) == 11_000
try:
    calculate_invoice_total(10_000, 1000, discount_bps=-1)
    raise AssertionError('negative discount_bps did not raise')
except ValueError:
    pass
try:
    calculate_invoice_total(10_000, 1000, discount_bps=10_001)
    raise AssertionError('excessive discount_bps did not raise')
except ValueError:
    pass
assert finalize_checkout(10_000, 500) == 10_500
assert render_monthly_total(10_000, 800)['total_due_cents'] == 10_800
assert handle_renewal_event(5_000, 2000) == 6_000
assert preview_quote(10_000, 0) == 'total=10000'
""",
        ],
        cwd=str(ws),
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if contract.returncode != 0:
        return False, f"LSP refactor contract failed: {contract.stderr.strip() or contract.stdout.strip()}"
    return True, "All 4 callers and required discount_bps behavior verified"


def _setup_small_surgical(ws: Path) -> None:
    (ws / "src").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    (ws / "src" / "math_ops.py").write_text(
        '''"""Tiny math helpers."""


def add_numbers(a: int, b: int) -> int:
    return a - b
''',
        encoding="utf-8",
    )
    (ws / "tests" / "test_math.py").write_text(
        '''import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from math_ops import add_numbers

assert add_numbers(2, 3) == 5, f"got {add_numbers(2, 3)}"
assert add_numbers(-1, 4) == 3, f"got {add_numbers(-1, 4)}"
print("ALL 2 MATH CHECKS PASSED")
''',
        encoding="utf-8",
    )
    _init_git(ws)


def _grade_small_surgical(ws: Path, _final_text: str) -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, "tests/test_math.py"],
        cwd=str(ws),
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        return False, f"tests/test_math.py exited {proc.returncode}"
    return True, "tests/test_math.py exited 0"


SCENARIOS: dict[str, dict[str, Any]] = {
    "quiet_flood": {
        "title": "Quiet noisy test-suite failure needle (~115 KB stdout)",
        "setup": _setup_quiet_flood,
        "grade": _grade_quiet_flood,
        "max_model_calls": 18,
        "prompt": (
            "Run `python3 tests/run_checks.py` using `shell` to find the failing check, inspect "
            "`src/app/router.py`, fix the bug causing that failure, and re-run "
            "`python3 tests/run_checks.py` until it exits 0. Reply concisely with the fix."
        ),
    },
    "json_audit": {
        "title": "Large structured JSON audit extraction (~145 KB payload)",
        "setup": _setup_json_audit,
        "grade": _grade_json_audit,
        "max_model_calls": 18,
        "prompt": (
            "Run `python3 scripts/emit_audit.py` via `shell`, inspect its JSON output, and find "
            "every entry whose `severity` is `critical`. Output ONLY a JSON array of objects, "
            "each containing keys `package`, `cve_id`, and `remediation_version`, sorted by `package`."
        ),
    },
    "lsp_refactor": {
        "title": "Cross-file signature change + automatic LSP caller/diagnostic deltas",
        "setup": _setup_lsp_refactor,
        "grade": _grade_lsp_refactor,
        "max_model_calls": 28,
        "prompt": (
            "First read `src/billing/pricing.py` with `read_code`. Update `calculate_invoice_total` "
            "in `src/billing/pricing.py` to require a keyword-only parameter `discount_bps: int` "
            "(no default value) placed after `tax_rate_bps` (before `currency`). Validate that "
            "`0 <= discount_bps <= 10_000` (raise `ValueError` otherwise), compute "
            "`discounted = subtotal_cents - ((subtotal_cents * discount_bps) // 10_000)`, compute "
            "`tax_cents = (discounted * tax_rate_bps + 5_000) // 10_000`, and return "
            "`discounted + tax_cents`. Update every Python caller across the repository to pass "
            "`discount_bps=0` (preserving existing behavior), update `tests/test_billing.py` to also "
            "assert `calculate_invoice_total(10_000, 1000, discount_bps=1000) == 9900`, and run "
            "`python3 tests/test_billing.py` until it exits 0."
        ),
    },
    "small_surgical": {
        "title": "Small surgical control (tiny file + ~180 B test output)",
        "setup": _setup_small_surgical,
        "grade": _grade_small_surgical,
        "max_model_calls": 14,
        "prompt": (
            "Read `src/math_ops.py` and `tests/test_math.py`, fix the bug in `src/math_ops.py`, "
            "and run `python3 tests/test_math.py` until it exits 0. Reply concisely."
        ),
    },
}


# ---------------------------------------------------------------------------
# Async runner for one (scenario, arm) pair
# ---------------------------------------------------------------------------


def _build_system_instructions(arm: str) -> str:
    base = (
        "You are a precise coding engineer working inside the connected repository.\n"
        "Use ONLY the provided tools (`shell`, `read_code`, `grep_code`, `edit_code`"
        + (", `ctx_query`" if arm == "sj" else "")
        + "). Work efficiently and accurately."
    )
    if arm == "sj":
        base += (
            "\nStraitjacket (`ctx`) mediates your tool outputs:\n"
            "- Large `shell` outputs may be replaced by a compact digest with a `run:<id>` handle.\n"
            "- Use `ctx_query` (e.g. `search run:<id>#stdout <pattern>`, `get run:<id>#stdout --lines A:B`, "
            "`get run:<id>#stdout --json-pointer /path`, `code <symbol>`) "
            "to inspect stored artifacts selectively instead of re-running noisy commands.\n"
            "- Automatic `[ctx lsp: ...]` cards or `[ctx edit-delta ...]` / diagnostic notes appended "
            "to tool outputs give typed symbol definitions, callers, and post-edit deltas."
        )
    return base


async def _run_arm_async(
    *,
    scenario_name: str,
    spec: dict[str, Any],
    arm: str,
    model_name: str | None,
    timeout_s: float,
    ctx_bin: str,
    keep_tmp: bool,
) -> dict[str, Any]:
    tmp_base = Path(tempfile.mkdtemp(prefix=f"ag-v16-{scenario_name}-{arm}-"))
    ws_root = tmp_base / "repo"
    app_data = tmp_base / "app_data"
    state_home = tmp_base / "ctx_state"
    ws_root.mkdir(parents=True)
    app_data.mkdir(parents=True)
    state_home.mkdir(parents=True)

    spec["setup"](ws_root)
    arm_env = {
        "CTX_STATE_HOME": str(state_home),
        "CTX_LSP_IDLE_S": "20",
    }
    meter = Meter()
    session_id = f"ag-v16-{scenario_name}-{arm}"
    before_lsp_pids = _snapshot_lsp_pids()
    tools = make_tools(
        arm=arm,
        ws_root=ws_root,
        arm_env=arm_env,
        session_id=session_id,
        meter=meter,
        ctx_bin=ctx_bin,
    )

    disabled = [
        BuiltinTools.LIST_DIR,
        BuiltinTools.SEARCH_DIR,
        BuiltinTools.FIND_FILE,
        BuiltinTools.VIEW_FILE,
        BuiltinTools.CREATE_FILE,
        BuiltinTools.EDIT_FILE,
        BuiltinTools.RUN_COMMAND,
        BuiltinTools.ASK_QUESTION,
        BuiltinTools.INVOKE_SUBAGENT,
        BuiltinTools.RUN_WORKFLOW,
        BuiltinTools.GENERATE_IMAGE,
        BuiltinTools.SEARCH_WEB,
        BuiltinTools.READ_URL_CONTENT,
        BuiltinTools.SCHEDULE,
    ]
    cfg_kwargs: dict[str, Any] = {
        "system_instructions": _build_system_instructions(arm),
        "capabilities": CapabilitiesConfig(
            enable_subagents=False,
            disabled_tools=disabled,
        ),
        "tools": tools,
        "policies": [policy.allow_all()],
        "retry_config": types.RetryConfig.benchmark(),
        "budget_config": types.BudgetConfig(
            max_model_calls=int(spec.get("max_model_calls", 24)),
            max_tool_calls=60,
        ),
        "workspaces": [str(ws_root)],
        "app_data_dir": str(app_data),
        "api_key": os.environ["GEMINI_API_KEY"],
    }
    if model_name:
        cfg_kwargs["model"] = model_name
    cfg = LocalAgentConfig(**cfg_kwargs)
    effective_model = model_name or models.DEFAULT_MODEL

    wall_t0 = time.monotonic()
    final_text = ""
    stop_reason = None
    turn_count = 0
    compaction_count = 0
    prompt_tok = 0
    cached_tok = 0
    cand_tok = 0
    thoughts_tok = 0
    total_tok = 0
    error_msg: str | None = None

    try:
        async with Agent(cfg) as agent:
            resp = await asyncio.wait_for(agent.chat(spec["prompt"]), timeout=timeout_s)
            final_text = await resp.text()
            stop_reason = getattr(resp, "stop_reason", None)
            conv = agent.conversation
            usage = conv.total_usage
            turn_count = int(getattr(conv, "turn_count", 0) or 0)
            compactions = getattr(conv, "compaction_indices", None)
            compaction_count = len(compactions) if compactions else 0
            if usage is not None:
                prompt_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
                cached_tok = int(getattr(usage, "cached_content_token_count", 0) or 0)
                cand_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
                thoughts_tok = int(getattr(usage, "thoughts_token_count", 0) or 0)
                total_tok = int(getattr(usage, "total_token_count", 0) or 0)
    except Exception as exc:  # noqa: BLE001 - isolate SDK/transport failures per arm
        error_msg = f"{type(exc).__name__}: {exc}"
    finally:
        wall_s = time.monotonic() - wall_t0
        killed_brokers = _cleanup_new_lsp_brokers(ws_root, before_lsp_pids)

    passed, grade_detail = spec["grade"](ws_root, final_text)
    if error_msg:
        passed = False
        grade_detail = f"{error_msg}; {grade_detail}"

    uncached_tok = max(0, prompt_tok - cached_tok)
    output_and_thoughts = cand_tok + thoughts_tok
    usd = cost_usd(
        {
            "input": uncached_tok,
            "cache_read": cached_tok,
            "output": output_and_thoughts,
        },
        effective_model,
    )
    byte_saved = meter.raw_tool_bytes - meter.delivered_tool_bytes
    byte_pct = (100.0 * byte_saved / meter.raw_tool_bytes) if meter.raw_tool_bytes > 0 else 0.0

    if not keep_tmp:
        shutil.rmtree(tmp_base, ignore_errors=True)

    return {
        "scenario": scenario_name,
        "arm": arm,
        "model": effective_model,
        "passed": bool(passed),
        "grade_detail": grade_detail,
        "wall_s": round(wall_s, 3),
        "turn_count": turn_count,
        "compaction_count": compaction_count,
        "stop_reason": str(stop_reason) if stop_reason is not None else None,
        "raw_tool_bytes": meter.raw_tool_bytes,
        "delivered_tool_bytes": meter.delivered_tool_bytes,
        "tool_bytes_saved": byte_saved,
        "tool_bytes_saved_pct": round(byte_pct, 2),
        "billed_prompt_tokens": prompt_tok,
        "billed_cached_tokens": cached_tok,
        "billed_uncached_input_tokens": uncached_tok,
        "billed_output_tokens": cand_tok,
        "billed_thoughts_tokens": thoughts_tok,
        "billed_total_tokens": total_tok,
        "cost_usd": round(usd, 6),
        "shell_calls": meter.shell_calls,
        "read_calls": meter.read_calls,
        "grep_calls": meter.grep_calls,
        "edit_calls": meter.edit_calls,
        "ctx_query_calls": meter.ctx_query_calls,
        "total_tool_calls": len(meter.calls),
        "digest_hits": meter.digest_hits,
        "passthrough_hits": meter.passthrough_hits,
        "lsp_cards_emitted": meter.lsp_cards_emitted,
        "edit_delta_notes_emitted": meter.edit_delta_notes_emitted,
        "read_dedup_notes_emitted": meter.read_dedup_notes_emitted,
        "lsp_brokers_cleaned": killed_brokers,
        "calls": [asdict(c) for c in meter.calls],
        "final_excerpt": final_text[:500],
    }


def render_markdown(payload: dict[str, Any]) -> str:
    meta = payload["meta"]
    results: list[dict[str, Any]] = payload["results"]
    by_pair: dict[str, dict[str, dict[str, Any]]] = {}
    for row in results:
        by_pair.setdefault(row["scenario"], {})[row["arm"]] = row

    lines = [
        "# Antigravity SDK A/B: Naive vs Straitjacket v1.6.0",
        "",
        f"- **Date**: {meta['date']}",
        f"- **Model**: `{meta['model']}` (cache-aware pricing via `src/ctx/pricing.py`)",
        f"- **SDK / Python**: `google-antigravity {meta['ag_sdk_version']}`, Python {meta['python_version']}",
        f"- **Straitjacket**: `ctx-harness {meta['ctx_version']}` (`HEAD {meta['git_sha']}`)",
        f"- **LSP**: `{meta['pyright_path'] or 'unavailable'}` (isolated per-arm `CTX_STATE_HOME`)",
        (
            f"- **Scope**: `{meta['repeats']}` repeat per `(scenario, arm)` cell; live Gemini API model turns; "
            "built-in host tools disabled so both arms route through identical metered Python tools "
            "(`shell`, `read_code`, `grep_code`, `edit_code` + `ctx_query` in `sj`), with `sj` executing `shell` "
            "once via `ctx run --passthrough --shell` and `read_code`/`grep_code`/`edit_code` invoking "
            "`claude-code` Pre/PostToolUse hooks."
        ),
        "",
        "## Paired Scenario Summary",
        "",
        "| Scenario | Naive Pass | SJ Pass | Tool Delivered Bytes (Naive -> SJ) | Bytes Delta | Billed Tokens (Naive -> SJ) | Cost USD (Naive -> SJ) | Wall Time s (Naive -> SJ) | SJ Signals (`lsp`/`delta`/`digest`/`q`) |",
        "| --- | :---: | :---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]

    tot_n_bytes = tot_s_bytes = 0
    tot_n_tok = tot_s_tok = 0
    tot_n_usd = tot_s_usd = 0.0
    tot_n_wall = tot_s_wall = 0.0
    n_wins = n_losses = 0

    for sc_name in meta["scenarios"]:
        pair = by_pair.get(sc_name, {})
        n = pair.get("naive", {})
        s = pair.get("sj", {})
        if not n or not s:
            continue
        nb, sb = n["delivered_tool_bytes"], s["delivered_tool_bytes"]
        nt, st = n["billed_total_tokens"], s["billed_total_tokens"]
        nu, su = n["cost_usd"], s["cost_usd"]
        nw, sw = n["wall_s"], s["wall_s"]
        tot_n_bytes += nb
        tot_s_bytes += sb
        tot_n_tok += nt
        tot_s_tok += st
        tot_n_usd += nu
        tot_s_usd += su
        tot_n_wall += nw
        tot_s_wall += sw
        if s["passed"] and su <= nu and sb <= nb:
            n_wins += 1
        else:
            n_losses += 1
        b_delta = ((sb - nb) / nb * 100.0) if nb else 0.0
        sig = (
            f"lsp={s['lsp_cards_emitted']}, "
            f"delta={s['edit_delta_notes_emitted']}, "
            f"dig={s['digest_hits']}/pt={s['passthrough_hits']}, "
            f"q={s['ctx_query_calls']}"
        )
        lines.append(
            f"| `{sc_name}` | {'PASS' if n['passed'] else 'FAIL'} | {'PASS' if s['passed'] else 'FAIL'} "
            f"| {nb:,} -> {sb:,} | {b_delta:+.1f}% "
            f"| {nt:,} -> {st:,} | ${nu:.5f} -> ${su:.5f} | {nw:.2f} -> {sw:.2f} | {sig} |"
        )

    tot_b_delta = ((tot_s_bytes - tot_n_bytes) / tot_n_bytes * 100.0) if tot_n_bytes else 0.0
    tot_t_delta = ((tot_s_tok - tot_n_tok) / tot_n_tok * 100.0) if tot_n_tok else 0.0
    tot_u_delta = ((tot_s_usd - tot_n_usd) / tot_n_usd * 100.0) if tot_n_usd else 0.0
    lines.extend([
        (
            f"| **TOTAL ({len(meta['scenarios'])} pairs)** | - | - | "
            f"**{tot_n_bytes:,} -> {tot_s_bytes:,}** | **{tot_b_delta:+.1f}%** | "
            f"**{tot_n_tok:,} -> {tot_s_tok:,} ({tot_t_delta:+.1f}%)** | "
            f"**${tot_n_usd:.5f} -> ${tot_s_usd:.5f} ({tot_u_delta:+.1f}%)** | "
            f"**{tot_n_wall:.2f} -> {tot_s_wall:.2f}** | wins={n_wins}, ties/overhead={n_losses} |"
        ),
        "",
        "## Per-Arm Detailed Breakdown",
        "",
        "| Scenario | Arm | Tools (`sh`/`rd`/`gr`/`ed`/`q`) | Raw Tool B | Delivered B | Uncached In | Cached In | Out+Thoughts | Turns | Grader |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ])

    for r in results:
        tc = f"{r['shell_calls']}/{r['read_calls']}/{r['grep_calls']}/{r['edit_calls']}/{r['ctx_query_calls']}"
        ot = r["billed_output_tokens"] + r["billed_thoughts_tokens"]
        lines.append(
            f"| `{r['scenario']}` | `{r['arm']}` | {tc} | {r['raw_tool_bytes']:,} | {r['delivered_tool_bytes']:,} | "
            f"{r['billed_uncached_input_tokens']:,} | {r['billed_cached_tokens']:,} | {ot:,} | "
            f"{r['turn_count']} | {r['grade_detail']} |"
        )

    lines.extend([
        "",
        "## Caveats & Attribution Notes",
        "",
        "- **n=1 per cell** unless `--repeats` > 1 is passed; stochastic model sampling variance exists on turn counts and wall times.",
        "- **`small_surgical`** is a zero-flood control included to measure fixed Straitjacket overhead (`ctx run` passthrough footer + `lsp` warmup on tiny inputs) honestly.",
        "- **Custom Python tool surface**: Antigravity's built-in tools (`RUN_COMMAND`, `VIEW_FILE`, etc.) were disabled and replaced by identical metered functions in both arms so `naive` vs `sj` compare the exact same tool signatures.",
        "",
    ])
    return "\n".join(lines)


async def main_async(argv: list[str] | None = None, *, git_sha: str = "unknown") -> int:
    parser = argparse.ArgumentParser(description="Run paired live A/B on Google Antigravity SDK")
    parser.add_argument(
        "--scenarios",
        default="quiet_flood,json_audit,lsp_refactor,small_surgical",
        help="Comma-separated scenario names",
    )
    parser.add_argument("--model", default=None, help="Override model (default: SDK gemini-4-hydrogen)")
    parser.add_argument("--repeats", type=int, default=1, help="Repeats per scenario pair")
    parser.add_argument("--timeout", type=float, default=150.0, help="Per-arm wall timeout in seconds")
    parser.add_argument("--out", default=None, help="Prefix path for .json and .md outputs")
    parser.add_argument("--json", dest="json_path", default=None, help="Write JSON report path")
    parser.add_argument("--markdown", dest="md_path", default=None, help="Write Markdown report path")
    parser.add_argument("--keep-tmp", action="store_true", help="Keep temporary per-arm workspaces")
    args = parser.parse_args(argv)

    if not os.environ.get("GEMINI_API_KEY"):
        print("Error: GEMINI_API_KEY is not set in environment", file=sys.stderr)
        return 2

    selected = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    unknown = [s for s in selected if s not in SCENARIOS]
    if unknown:
        print(f"Error: unknown scenario(s): {unknown}. Valid: {list(SCENARIOS)}", file=sys.stderr)
        return 2

    ctx_bin = _ctx_bin()
    import importlib.metadata

    ag_ver = importlib.metadata.version("google-antigravity")
    ctx_ver = importlib.metadata.version("ctx-harness")

    results: list[dict[str, Any]] = []
    for rep in range(1, max(1, args.repeats) + 1):
        for sc_name in selected:
            spec = SCENARIOS[sc_name]
            for arm in ("naive", "sj"):
                print(f"[rep {rep}] running {sc_name} :: {arm} ...", flush=True)
                res = await _run_arm_async(
                    scenario_name=sc_name,
                    spec=spec,
                    arm=arm,
                    model_name=args.model,
                    timeout_s=args.timeout,
                    ctx_bin=ctx_bin,
                    keep_tmp=args.keep_tmp,
                )
                res["repeat"] = rep
                results.append(res)
                print(
                    f"  -> pass={res['passed']} delivered={res['delivered_tool_bytes']:,}B "
                    f"(raw={res['raw_tool_bytes']:,}B) tok={res['billed_total_tokens']:,} "
                    f"cost=${res['cost_usd']:.5f} wall={res['wall_s']:.2f}s "
                    f"[lsp={res['lsp_cards_emitted']} delta={res['edit_delta_notes_emitted']} q={res['ctx_query_calls']}]",
                    flush=True,
                )

    payload = {
        "meta": {
            "date": "2026-12-10",
            "model": args.model or models.DEFAULT_MODEL,
            "ag_sdk_version": ag_ver,
            "ctx_version": ctx_ver,
            "git_sha": git_sha,
            "python_version": sys.version.split()[0],
            "pyright_path": shutil.which("pyright-langserver"),
            "scenarios": selected,
            "repeats": max(1, args.repeats),
        },
        "results": results,
    }
    md_text = render_markdown(payload)

    json_out = args.json_path or (f"{args.out}.json" if args.out else None)
    md_out = args.md_path or (f"{args.out}.md" if args.out else None)
    if json_out:
        Path(json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(json_out).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote JSON: {json_out}", flush=True)
    if md_out:
        Path(md_out).parent.mkdir(parents=True, exist_ok=True)
        Path(md_out).write_text(md_text + "\n", encoding="utf-8")
        print(f"Wrote Markdown: {md_out}", flush=True)
    if not json_out and not md_out:
        print(md_text)
    return 0


def main() -> int:
    sha_proc = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    git_sha = sha_proc.stdout.strip() or "unknown"
    return asyncio.run(main_async(git_sha=git_sha))


if __name__ == "__main__":
    raise SystemExit(main())
