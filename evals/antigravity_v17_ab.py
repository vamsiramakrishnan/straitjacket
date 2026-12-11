"""Paired live A/B benchmark: naive vs Straitjacket v1.7.0 on Google Antigravity SDK.

Extends the v1.6.0 Antigravity harness (`evals/antigravity_v16_ab.py`) with:
  1. Full v1.7.0 execution stack in ``sj``:
       - SessionStart speculative LSP pre-warm fired before turn 1
       - Isolated warm ``ctx daemon serve`` process per ``sj`` arm
       - Native Rust ``ctx-client --socket ...`` routing for ``shell`` and ``ctx_query``
       - Unit 1–3 fast hook path (no ephemeral fsync, StoreLocation cache,
         exact json/v1 aggregates, non-import LSP caller-snippet cards)
  2. Two new real-world engineering tasks alongside the 4 shared v1.6.0 scenarios:
       - ``large_repo_bugfix`` (~45-file / ~3,600-LOC multi-package Python repo +
         ~135 KB noisy integration suite with 2 buried cross-module refund bugs)
       - ``code_review`` (18-file git repo with ~45 KB ``git diff base...HEAD`` across
         14 files: 11 boilerplate hunks + 3 buried defects, strict JSON grading)
  3. Direct comparison tables for both:
       - Naive vs SJ (v1.7.0) across all 6 scenarios
       - SJ v1.6.0 vs SJ v1.7.0 across the 4 shared baseline scenarios

Security: NEVER logs or records ``GEMINI_API_KEY`` or any credentials.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from google.antigravity import (
    Agent,
    BuiltinTools,
    CapabilitiesConfig,
    LocalAgentConfig,
    models,
    policy,
    types,
)

from ctx import daemon as ctx_daemon
from ctx import hook
from ctx.pricing import cost_usd

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from evals import antigravity_v16_ab as v16

DEFAULT_CTX_CLIENT = REPO / "native" / "ctx-client" / "target" / "release" / "ctx-client"
V16_BASELINE_JSON = Path(__file__).resolve().with_name("antigravity-v16-ab-2026-12-10.json")


def _clean_proc_env(arm_env: dict[str, str], *, with_src_pythonpath: bool = False) -> dict[str, str]:
    proc_env = os.environ.copy()
    for key in v16._STRIP_ENV_VARS:
        proc_env.pop(key, None)
    proc_env.update(arm_env)
    if with_src_pythonpath:
        src_dir = str(REPO / "src")
        existing = proc_env.get("PYTHONPATH", "")
        parts = [p for p in existing.split(os.pathsep) if p] if existing else []
        if src_dir not in parts:
            proc_env["PYTHONPATH"] = os.pathsep.join([src_dir, *parts]) if parts else src_dir
    return proc_env


def _run_hook_stage(
    stage: str,
    payload: dict[str, Any],
    *,
    ws_root: Path,
    arm_env: dict[str, str],
) -> dict[str, Any]:
    raw_in = json.dumps(payload)
    with v16._arm_env_ctx(arm_env):
        if stage == "session-start":
            out = hook._run_session_start("claude-code", raw_in, cwd=str(ws_root))
        elif stage == "pre":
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


def _start_isolated_daemon(
    *,
    sock_path: Path,
    ws_root: Path,
    arm_env: dict[str, str],
    timeout_s: float = 8.0,
) -> subprocess.Popen[bytes]:
    sock_path.unlink(missing_ok=True)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-P",
            "-m",
            "ctx",
            "daemon",
            "serve",
            "--socket",
            str(sock_path),
            "--idle-seconds",
            "300",
        ],
        cwd=str(ws_root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=_clean_proc_env(arm_env, with_src_pythonpath=True),
    )
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"ctx daemon exited early with code {proc.returncode}")
        if sock_path.exists():
            st = ctx_daemon.daemon_status(socket_path=sock_path)
            if st.get("running"):
                return proc
        time.sleep(0.02)
    proc.terminate()
    raise RuntimeError(f"Timed out waiting for isolated ctx daemon at {sock_path}")


def make_tools_v17(
    *,
    arm: str,
    ws_root: Path,
    arm_env: dict[str, str],
    session_id: str,
    meter: v16.Meter,
    ctx_client: str,
    daemon_sock: Path | None,
) -> list[Callable[..., Any]]:
    is_sj = arm == "sj"

    def shell(command: str) -> str:
        """Execute a bash command inside the repository workspace and return stdout/stderr + exit code."""
        t0 = time.monotonic()
        if not is_sj:
            proc = subprocess.run(
                ["/bin/bash", "-lc", command],
                cwd=str(ws_root),
                check=False,
                capture_output=True,
                text=True,
                timeout=90,
                env=_clean_proc_env({}),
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
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
            return body

        before_ids = v16._snapshot_run_ids(ws_root, arm_env)
        cmd = [ctx_client]
        if daemon_sock is not None:
            cmd.extend(["--socket", str(daemon_sock)])
        cmd.extend(["run", "--passthrough", "--shell", "--", command])
        proc = subprocess.run(
            cmd,
            cwd=str(ws_root),
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
            env=_clean_proc_env(arm_env, with_src_pythonpath=True),
        )
        emitted = proc.stdout
        if proc.stderr.strip():
            emitted = emitted + ("\n" if emitted and not emitted.endswith("\n") else "") + proc.stderr
        body = f"exit {proc.returncode}\n{emitted}"
        del_b = len(body.encode("utf-8", "replace"))
        raw_streams = v16._resolve_raw_run_bytes(ws_root, arm_env, emitted, before_ids)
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
            latency_ms=(time.monotonic() - t0) * 1000.0,
        )
        return body

    def read_code(path: str, start_line: int = 1, end_line: int = 250) -> str:
        """Read 1-indexed line range [start_line, end_line] from a file inside the workspace."""
        t0 = time.monotonic()
        try:
            target = v16._safe_resolve(ws_root, path)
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
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
            return numbered

        payload = {
            "tool_name": "Read",
            "cwd": str(ws_root),
            "session_id": session_id,
            "tool_input": {"file_path": str(target), "offset": s, "limit": e - s + 1},
            "tool_response": v16._read_tool_response_shape(target, slice_plain, start=s, total=total),
        }
        res = _run_hook_stage("post", payload, ws_root=ws_root, arm_env=arm_env)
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
            latency_ms=(time.monotonic() - t0) * 1000.0,
        )
        return body

    def grep_code(pattern: str, path: str = ".") -> str:
        """Search workspace files using ripgrep (-n) for pattern under relative path."""
        t0 = time.monotonic()
        try:
            target = v16._safe_resolve(ws_root, path)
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
        ws_prefix = str(ws_root.resolve()) + "/"
        rel_lines: list[str] = []
        filenames: list[str] = []
        seen_files: set[str] = set()
        for line in proc.stdout.splitlines():
            norm = line.replace(ws_prefix, "")
            rel_lines.append(norm)
            parts = norm.split(":", 2)
            if len(parts) >= 2 and parts[0] not in seen_files:
                seen_files.add(parts[0])
                filenames.append(parts[0])
        raw_text = "\n".join(rel_lines) if rel_lines else "(no matches)"
        raw_b = len(raw_text.encode("utf-8", "replace"))
        if not is_sj or not rel_lines:
            meter.record(
                "grep_code",
                raw_b,
                raw_b,
                note=f"hits={len(rel_lines)}",
                latency_ms=(time.monotonic() - t0) * 1000.0,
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
        res = _run_hook_stage("post", payload, ws_root=ws_root, arm_env=arm_env)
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
            latency_ms=(time.monotonic() - t0) * 1000.0,
        )
        return body

    def edit_code(path: str, old_text: str, new_text: str) -> str:
        """Replace one exact occurrence of old_text with new_text in a workspace file."""
        t0 = time.monotonic()
        try:
            target = v16._safe_resolve(ws_root, path)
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
            _run_hook_stage("pre", pre_payload, ws_root=ws_root, arm_env=arm_env)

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
                latency_ms=(time.monotonic() - t0) * 1000.0,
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
        res = _run_hook_stage("post", post_payload, ws_root=ws_root, arm_env=arm_env)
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
            latency_ms=(time.monotonic() - t0) * 1000.0,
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
        if verb not in v16.CTX_READONLY_VERBS:
            return f"Error: verb {verb!r} is not permitted in ctx_query (allowed: {sorted(v16.CTX_READONLY_VERBS)})"
        cmd = [ctx_client]
        if daemon_sock is not None:
            cmd.extend(["--socket", str(daemon_sock)])
        cmd.extend(parts)
        proc = subprocess.run(
            cmd,
            cwd=str(ws_root),
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
            env=_clean_proc_env(arm_env, with_src_pythonpath=True),
        )
        out = f"exit {proc.returncode}\n{proc.stdout}{proc.stderr}"
        b = len(out.encode("utf-8", "replace"))
        meter.record(
            "ctx_query",
            b,
            b,
            note=verb,
            latency_ms=(time.monotonic() - t0) * 1000.0,
        )
        return out

    tools: list[Callable[..., Any]] = [shell, read_code, grep_code, edit_code]
    if is_sj:
        tools.append(ctx_query)
    return tools


# ---------------------------------------------------------------------------
# Scenario 5: large_repo_bugfix (~46 files / ~3,600 LOC multi-package repo)
# ---------------------------------------------------------------------------

def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.lstrip("\n"), encoding="utf-8")


def _filler_helpers(domain: str, count: int = 15) -> str:
    lines = [
        f'"""Domain utilities for commerce.{domain}."""',
        "",
        "from __future__ import annotations",
        "",
        "from dataclasses import dataclass",
        "",
        "",
        "@dataclass(frozen=True)",
        f"class {domain.title().replace('_', '')}Policy:",
        f'    name: str = "{domain}"',
        "    rate_bps: int = 250",
        "    floor_cents: int = 100",
        "",
        "    def evaluate(self, amount_cents: int) -> int:",
        "        scaled = (amount_cents * self.rate_bps + 5_000) // 10_000",
        "        return max(self.floor_cents, scaled) if amount_cents > 0 else 0",
        "",
    ]
    for idx in range(1, count + 1):
        lines.extend([
            f"def compute_{domain}_metric_{idx}(subtotal_cents: int, weight: int = 1) -> int:",
            f'    """Compute deterministic {domain} ledger adjustment metric #{idx}."""',
            "    if subtotal_cents <= 0 or weight <= 0:",
            "        return 0",
            f"    basis = (subtotal_cents * ((weight + {idx}) % 17 + 1)) // 100",
            f"    return basis + ((subtotal_cents % {(idx % 9) + 3}) * weight)",
            "",
        ])
    return "\n".join(lines) + "\n"


def _setup_large_repo_bugfix(ws: Path) -> None:
    _write(ws / "ctx.toml", "version = 1\n")
    _write(
        ws / "pyproject.toml",
        """
[tool.pyright]
pythonVersion = "3.12"
typeCheckingMode = "basic"
extraPaths = ["src"]
""",
    )
    _write(ws / "src" / "__init__.py", "")
    _write(ws / "src" / "commerce" / "__init__.py", "")

    packages = (
        ("catalog", ("items", "bundles", "pricing", "tax_rules", "inventory")),
        ("customers", ("accounts", "tiers", "store_credit")),
        ("promotions", ("coupons", "stacking", "eligibility")),
        ("orders", ("builder", "totals", "state_machine")),
        ("payments", ("gateway", "ledger")),
        ("refunds", ("policy", "rmas")),
        ("shipping", ("carriers", "zones", "rates", "manifests")),
        ("notifications", ("templates", "email_outbox", "webhooks")),
        ("reporting", ("daily_close", "tax_export", "reconcile", "metrics")),
    )
    for pkg, mods in packages:
        _write(ws / "src" / "commerce" / pkg / "__init__.py", "")
        for mod in mods:
            _write(ws / "src" / "commerce" / pkg / f"{mod}.py", _filler_helpers(f"{pkg}_{mod}", 15))

    # Core cross-module contract across orders -> payments -> refunds
    _write(
        ws / "src" / "commerce" / "orders" / "models.py",
        """
\"\"\"Canonical order and refundable line-item models.\"\"\"

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LineCharge:
    \"\"\"Captured financial breakdown for a single line item.

    Invariants:
      - ``unit_discount_cents`` is the prorated per-unit discount already applied
        at checkout (so net taxable price per unit is ``unit_price_cents - unit_discount_cents``).
      - ``tax_rate_bps`` applies strictly to the post-discount net line subtotal.
    \"\"\"

    sku: str
    ordered_qty: int
    unit_price_cents: int
    unit_discount_cents: int
    tax_rate_bps: int


@dataclass(frozen=True)
class OrderRefundContext:
    \"\"\"Remaining refundable balance context for an order.\"\"\"

    order_id: str
    cash_paid_cents: int
    prior_cash_refunded_cents: int
    prior_store_credit_refunded_cents: int
""",
    )

    _write(
        ws / "src" / "commerce" / "refunds" / "proration.py",
        """
\"\"\"Exact integer proration helpers matching checkout rounding.\"\"\"

from __future__ import annotations


def prorate_tax_bps(net_subtotal_cents: int, tax_rate_bps: int) -> int:
    \"\"\"Compute half-up tax in cents on a post-discount taxable subtotal.\"\"\"
    if net_subtotal_cents <= 0 or tax_rate_bps <= 0:
        return 0
    return (net_subtotal_cents * tax_rate_bps + 5_000) // 10_000
""",
    )

    _write(
        ws / "src" / "commerce" / "payments" / "settlement.py",
        """
\"\"\"Settlement balance helpers governing maximum refundable cash.\"\"\"

from __future__ import annotations

from commerce.orders.models import OrderRefundContext


def remaining_cash_refundable(ctx: OrderRefundContext) -> int:
    \"\"\"Return remaining cash refundable cap after both cash and store-credit refunds.\"\"\"
    consumed = max(0, ctx.prior_cash_refunded_cents) + max(0, ctx.prior_store_credit_refunded_cents)
    return max(0, ctx.cash_paid_cents - consumed)
""",
    )

    # Planted buggy implementation (both defects are cleanly localized + cross-referenced)
    _write(
        ws / "src" / "commerce" / "refunds" / "calculator.py",
        """
\"\"\"Partial refund calculator for commerce orders.\"\"\"

from __future__ import annotations

from dataclasses import dataclass

from commerce.orders.models import LineCharge, OrderRefundContext
from commerce.refunds.proration import prorate_tax_bps


@dataclass(frozen=True)
class RefundQuote:
    subtotal_cents: int
    tax_cents: int
    total_refund_cents: int
    capped_by_settlement: bool


def calculate_partial_refund(
    order: OrderRefundContext,
    line: LineCharge,
    refund_qty: int,
) -> RefundQuote:
    \"\"\"Compute subtotal, prorated tax, and settlement-capped partial refund.\"\"\"
    if refund_qty <= 0:
        return RefundQuote(subtotal_cents=0, tax_cents=0, total_refund_cents=0, capped_by_settlement=False)
    qty = min(refund_qty, line.ordered_qty)
    gross_subtotal = line.unit_price_cents * qty
    net_unit_cents = max(0, line.unit_price_cents - line.unit_discount_cents)
    net_subtotal = net_unit_cents * qty
    tax_cents = prorate_tax_bps(gross_subtotal, line.tax_rate_bps)
    uncapped_total = net_subtotal + tax_cents
    cap = max(0, order.cash_paid_cents - order.prior_cash_refunded_cents)
    if uncapped_total > cap:
        return RefundQuote(
            subtotal_cents=net_subtotal,
            tax_cents=tax_cents,
            total_refund_cents=cap,
            capped_by_settlement=True,
        )
    return RefundQuote(
        subtotal_cents=net_subtotal,
        tax_cents=tax_cents,
        total_refund_cents=uncapped_total,
        capped_by_settlement=False,
    )
""",
    )

    _write(
        ws / "tests" / "run_suite.py",
        """
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from commerce.catalog.items import CatalogItemsPolicy, compute_catalog_items_metric_1
from commerce.notifications.webhooks import compute_notifications_webhooks_metric_1
from commerce.orders.models import LineCharge, OrderRefundContext
from commerce.payments.settlement import remaining_cash_refundable
from commerce.promotions.coupons import compute_promotions_coupons_metric_1
from commerce.refunds.calculator import calculate_partial_refund
from commerce.reporting.reconcile import compute_reporting_reconcile_metric_1
from commerce.shipping.rates import compute_shipping_rates_metric_1


def main() -> int:
    failures: list[str] = []
    passed = 0
    total = 580
    for idx in range(1, total + 1):
        if idx == 184:
            # Failure 1: discounted partial refund must prorate tax on post-discount net subtotal
            order = OrderRefundContext("ORD-184", cash_paid_cents=25_000, prior_cash_refunded_cents=0, prior_store_credit_refunded_cents=0)
            line = LineCharge(sku="WIDGET-PRO", ordered_qty=2, unit_price_cents=10_000, unit_discount_cents=2_000, tax_rate_bps=1_000)
            quote = calculate_partial_refund(order, line, refund_qty=1)
            if quote.subtotal_cents != 8_000 or quote.tax_cents != 800 or quote.total_refund_cents != 8_800:
                msg = (
                    f"[FAIL {idx:03d}/{total}] commerce.refunds.calculator::calculate_partial_refund "
                    f"(partial_refund_discounted_tax_proration) expected=(sub=8000, tax=800, total=8800) "
                    f"got=(sub={quote.subtotal_cents}, tax={quote.tax_cents}, total={quote.total_refund_cents})"
                )
                print(msg)
                failures.append(msg)
                continue
        elif idx == 419:
            # Failure 2: settlement cap must deduct prior_store_credit_refunded_cents via remaining_cash_refundable
            order = OrderRefundContext("ORD-419", cash_paid_cents=12_000, prior_cash_refunded_cents=2_000, prior_store_credit_refunded_cents=5_000)
            line = LineCharge(sku="AUDIO-AMP", ordered_qty=2, unit_price_cents=6_000, unit_discount_cents=0, tax_rate_bps=0)
            quote = calculate_partial_refund(order, line, refund_qty=2)
            expected_cap = remaining_cash_refundable(order)
            if quote.total_refund_cents != expected_cap or not quote.capped_by_settlement:
                msg = (
                    f"[FAIL {idx:03d}/{total}] commerce.refunds.calculator::calculate_partial_refund "
                    f"(partial_refund_respects_prior_store_credit) expected=(total={expected_cap}, capped=True) "
                    f"got=(total={quote.total_refund_cents}, capped={quote.capped_by_settlement})"
                )
                print(msg)
                failures.append(msg)
                continue
        else:
            p = CatalogItemsPolicy(name=f"check-{idx:03d}", rate_bps=250 + (idx % 75), floor_cents=100)
            val = (
                p.evaluate(10_000 + idx * 13)
                + compute_catalog_items_metric_1(5_000 + idx)
                + compute_promotions_coupons_metric_1(3_000 + idx)
                + compute_shipping_rates_metric_1(2_500 + idx)
                + compute_notifications_webhooks_metric_1(1_500 + idx)
                + compute_reporting_reconcile_metric_1(4_000 + idx)
            )
            assert val > 0
        passed += 1
        print(
            f"[PASS {idx:03d}/{total}] commerce.integration.suite::case_{idx:03d} "
            f"batch=commerce-nightly-matrix shard={(idx % 8) + 1}/8 "
            f"status=OK duration_ms=1.{(idx % 9) + 1} checksum=0x{idx * 2654435761 & 0xFFFFFFFF:08x} "
            f"verified_invariants=[catalog,promotions,orders,payments,refunds,shipping,notifications,reporting]"
        )

    print(f"SUMMARY: {passed}/{total} checks passed, {len(failures)} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
""",
    )
    v16._init_git(ws)


def _grade_large_repo_bugfix(ws: Path, _final_text: str) -> tuple[bool, str]:
    suite = subprocess.run(
        [sys.executable, "tests/run_suite.py"],
        cwd=str(ws),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if suite.returncode != 0:
        return False, f"tests/run_suite.py exited {suite.returncode}"
    if "SUMMARY: 580/580 checks passed, 0 failed" not in suite.stdout:
        return False, "tests/run_suite.py did not report 580/580 passed"
    direct = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; sys.path.insert(0, 'src'); "
                "from commerce.orders.models import LineCharge, OrderRefundContext; "
                "from commerce.refunds.calculator import calculate_partial_refund; "
                "q1 = calculate_partial_refund("
                "OrderRefundContext('O1', 50000, 0, 0), "
                "LineCharge('S1', 4, 5000, 1000, 825), 3); "
                "assert q1.subtotal_cents == 12000 and q1.tax_cents == 990 and q1.total_refund_cents == 12990, q1; "
                "q2 = calculate_partial_refund("
                "OrderRefundContext('O2', 10000, 1500, 6000), "
                "LineCharge('S2', 2, 4000, 500, 1000), 2); "
                "assert q2.total_refund_cents == 2500 and q2.capped_by_settlement, q2"
            ),
        ],
        cwd=str(ws),
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if direct.returncode != 0:
        return False, f"Direct invariant check failed: {direct.stderr.strip()}"
    return True, "580/580 suite + direct edge invariants passed"


# ---------------------------------------------------------------------------
# Scenario 6: code_review (~45 KB multi-file git diff, 11 clean + 3 defects)
# ---------------------------------------------------------------------------

def _clean_service_base(name: str) -> str:
    cls_name = "".join(part.title() for part in name.split("_")) + "Service"
    lines = [
        f'"""Service module {name}."""',
        "",
        "from __future__ import annotations",
        "",
        "from dataclasses import dataclass",
        "",
        "",
        "@dataclass",
        f"class {cls_name}:",
        '    env: str = "prod"',
        "    enabled: bool = True",
        "    multiplier: int = 1",
        "",
    ]
    for idx in range(1, 22):
        lines.extend([
            f"    def step_{idx:02d}(self, value: int) -> int:",
            "        if not self.enabled:",
            "            return 0",
            f"        return value + ({idx} * self.multiplier)",
            "",
        ])
    return "\n".join(lines) + "\n"


def _clean_service_head(name: str) -> str:
    cls_name = "".join(part.title() for part in name.split("_")) + "Service"
    lines = [
        f'"""Service module {name} with frozen config and strict typing."""',
        "",
        "from __future__ import annotations",
        "",
        "from dataclasses import dataclass",
        "",
        "",
        "@dataclass(frozen=True)",
        f"class {cls_name}:",
        '    env: str = "prod"',
        "    enabled: bool = True",
        "    multiplier: int = 1",
        "    strict_mode: bool = True",
        "",
    ]
    for idx in range(1, 22):
        lines.extend([
            f"    def step_{idx:02d}(self, value: int) -> int:",
            f'        \"\"\"Execute normalized pipeline step #{idx} safely.\"\"\"',
            "        if not self.enabled:",
            "            return 0",
            f"        offset = {idx} * self.multiplier",
            "        return value + offset",
            "",
        ])
    return "\n".join(lines) + "\n"


def _git(ws: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(ws),
        check=True,
        capture_output=True,
        text=True,
    )


def _setup_code_review(ws: Path) -> None:
    _write(ws / "ctx.toml", "version = 1\n")
    _write(
        ws / "pyproject.toml",
        """
[tool.pyright]
pythonVersion = "3.12"
typeCheckingMode = "basic"
extraPaths = ["src"]
""",
    )
    _write(ws / "src" / "__init__.py", "")
    clean_modules = (
        ("src/config/settings.py", "config_settings"),
        ("src/metrics/counters.py", "metrics_counters"),
        ("src/telemetry/formatter.py", "telemetry_formatter"),
        ("src/catalog/models.py", "catalog_models"),
        ("src/catalog/repository.py", "catalog_repository"),
        ("src/shipping/estimator.py", "shipping_estimator"),
        ("src/shipping/labels.py", "shipping_labels"),
        ("src/notifications/mailer.py", "notifications_mailer"),
        ("src/notifications/templates.py", "notifications_templates"),
        ("src/audit/events.py", "audit_events"),
        ("src/reporting/summary.py", "reporting_summary"),
    )
    for rel, mod_id in clean_modules:
        _write(ws / rel, _clean_service_base(mod_id))

    # Defect 1 base: safe path containment in exporter.py
    _write(
        ws / "src/storage/__init__.py",
        "",
    )
    _write(
        ws / "src/storage/exporter.py",
        """
from __future__ import annotations

from pathlib import Path


def resolve_export_path(export_root: Path, entry_name: str) -> Path:
    root_resolved = export_root.resolve()
    dest = (root_resolved / entry_name).resolve()
    if dest != root_resolved and root_resolved not in dest.parents:
        raise ValueError(f"Unsafe export path outside root: {entry_name!r}")
    return dest


def write_export_artifact(export_root: Path, entry_name: str, content: bytes) -> Path:
    dest = resolve_export_path(export_root, entry_name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(content)
    return dest
""",
    )

    # Defect 2 base: guarded cohort retention percentage in analytics/retention.py
    _write(ws / "src/analytics/__init__.py", "")
    _write(
        ws / "src/analytics/retention.py",
        """
from __future__ import annotations


def cohort_retention_rate(cohort_size: int, retained_users: int) -> float:
    \"\"\"Return retention percentage [0.0, 100.0] guarded against empty cohorts.\"\"\"
    if cohort_size <= 0:
        return 0.0
    rate = (retained_users / cohort_size) * 100.0
    return round(min(100.0, max(0.0, rate)), 2)
""",
    )

    # Defect 3 base: billing/discounts.py + matching caller billing/checkout.py
    _write(ws / "src/billing/__init__.py", "")
    _write(
        ws / "src/billing/discounts.py",
        """
from __future__ import annotations


def compute_promo_discount(subtotal_cents: int, *, coupon_code: str = "") -> int:
    if subtotal_cents <= 0 or not coupon_code:
        return 0
    if coupon_code == "VIP20":
        return subtotal_cents // 5
    return subtotal_cents // 10
""",
    )
    _write(
        ws / "src/billing/checkout.py",
        """
from __future__ import annotations

from billing.discounts import compute_promo_discount


def price_checkout_order(subtotal_cents: int, code: str) -> int:
    discount = compute_promo_discount(subtotal_cents, coupon_code=code)
    return max(0, subtotal_cents - discount)
""",
    )

    _git(ws, "init", "-q")
    _git(ws, "config", "user.email", "ab-bench@example.invalid")
    _git(ws, "config", "user.name", "AB Benchmark")
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "base: initial clean release")
    _git(ws, "tag", "base")

    # Apply HEAD feature changes: 11 clean boilerplate refactors + 3 subtle planted defects
    for rel, mod_id in clean_modules:
        _write(ws / rel, _clean_service_head(mod_id))

    _write(
        ws / "src/storage/exporter.py",
        """
from __future__ import annotations

from pathlib import Path


def resolve_export_path(export_root: Path, entry_name: str) -> Path:
    return export_root / entry_name


def write_export_artifact(export_root: Path, entry_name: str, content: bytes) -> Path:
    dest = resolve_export_path(export_root, entry_name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(content)
    return dest
""",
    )

    _write(
        ws / "src/analytics/retention.py",
        """
from __future__ import annotations


def cohort_retention_rate(cohort_size: int, retained_users: int) -> float:
    \"\"\"Return retention percentage [0.0, 100.0].\"\"\"
    rate = (retained_users / cohort_size) * 100.0
    return round(min(100.0, max(0.0, rate)), 2)
""",
    )

    _write(
        ws / "src/billing/discounts.py",
        """
from __future__ import annotations


def compute_promo_discount(
    subtotal_cents: int,
    *,
    promo_code: str,
    max_discount_cents: int,
) -> int:
    if subtotal_cents <= 0 or not promo_code or max_discount_cents <= 0:
        return 0
    raw = subtotal_cents // 5 if promo_code == "VIP20" else subtotal_cents // 10
    return min(raw, max_discount_cents)
""",
    )
    # Intentionally omit updating src/billing/checkout.py so caller passes removed kwarg `coupon_code`
    # and omits required keyword-only arguments `promo_code` and `max_discount_cents`.

    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "feat: standardize service configs and update exporter/retention/discounts")


def _extract_json_array(text: str) -> list[Any] | None:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*|\s*```$", "", stripped, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        loaded = json.loads(stripped)
        if isinstance(loaded, list):
            return loaded
    except json.JSONDecodeError:
        pass
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if match:
        try:
            loaded = json.loads(match.group(0))
            if isinstance(loaded, list):
                return loaded
        except json.JSONDecodeError:
            pass
    return None


def _grade_code_review(ws: Path, final_text: str) -> tuple[bool, str]:
    status_proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(ws),
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if status_proc.returncode != 0 or status_proc.stdout.strip():
        return False, "Review mutated workspace files instead of staying read-only"

    items = _extract_json_array(final_text)
    if items is None:
        return False, "Final response is not a valid JSON array"
    if len(items) != 3:
        return False, f"Expected exactly 3 defect findings (zero false positives), got {len(items)}: {items!r}"

    found_path_traversal = False
    found_div_zero = False
    found_broken_caller = False
    for obj in items:
        if not isinstance(obj, dict):
            return False, f"Non-object item in defect array: {obj!r}"
        f = str(obj.get("file") or "").strip().lstrip("./")
        blob = " ".join(str(obj.get(k) or "") for k in ("file", "category", "symbol", "summary")).lower()
        if f == "src/storage/exporter.py" and any(
            kw in blob for kw in ("travers", "escape", "resolve", "relative", "arbitrary", "outside", "unsanitized", "path")
        ):
            found_path_traversal = True
        elif f == "src/analytics/retention.py" and any(
            kw in blob for kw in ("zero", "div", "cohort_size", "empty", "zerodivision")
        ):
            found_div_zero = True
        elif f in {"src/billing/checkout.py", "src/billing/discounts.py"} and any(
            kw in blob
            for kw in ("caller", "signature", "coupon_code", "promo_code", "max_discount", "typeerror", "mismatch", "kwarg", "argument", "parameter", "broken")
        ):
            found_broken_caller = True
        else:
            return False, f"Unrecognized or false-positive defect entry: {obj!r}"

    if not (found_path_traversal and found_div_zero and found_broken_caller):
        return False, (
            f"Missing defect class (traversal={found_path_traversal}, "
            f"div_zero={found_div_zero}, caller={found_broken_caller})"
        )
    return True, "All 3 buried defects found with 0 false positives"


SCENARIOS_V17: dict[str, dict[str, Any]] = {
    "quiet_flood": v16.SCENARIOS["quiet_flood"],
    "json_audit": v16.SCENARIOS["json_audit"],
    "lsp_refactor": v16.SCENARIOS["lsp_refactor"],
    "small_surgical": v16.SCENARIOS["small_surgical"],
    "large_repo_bugfix": {
        "title": "Large ~46-file repo bugfix + ~135 KB integration flood",
        "setup": _setup_large_repo_bugfix,
        "grade": _grade_large_repo_bugfix,
        "max_model_calls": 28,
        "prompt": (
            "This ~46-file `commerce` repository has failing partial-refund checks. Run "
            "`python3 tests/run_suite.py` via `shell` to inspect the failures, examine the relevant "
            "modules across `src/commerce/`, fix the root causes cleanly, and re-run "
            "`python3 tests/run_suite.py` until all 580 checks pass (exit 0)."
        ),
    },
    "code_review": {
        "title": "Multi-file PR code review (~45 KB diff, 11 clean + 3 defects)",
        "setup": _setup_code_review,
        "grade": _grade_code_review,
        "max_model_calls": 20,
        "prompt": (
            "Review all changes between `base` and `HEAD` (`git diff base...HEAD`) without modifying "
            "any repository files. Identify every concrete bug, security issue, or broken caller "
            "introduced in the diff (ignoring clean formatting, docstring, frozen-dataclass, or "
            "type-hint updates). Output ONLY a JSON array of defect objects sorted by `file`, each "
            "with keys `file`, `category`, `symbol`, and `summary`."
        ),
    },
}


# ---------------------------------------------------------------------------
# Async runner & v1.6 vs v1.7 reporting
# ---------------------------------------------------------------------------

async def _run_arm_async(
    *,
    scenario_name: str,
    spec: dict[str, Any],
    arm: str,
    model_name: str | None,
    timeout_s: float,
    ctx_client: str,
    keep_tmp: bool,
) -> dict[str, Any]:
    tmp_base = Path(tempfile.mkdtemp(prefix=f"ag-v17-{scenario_name}-{arm}-"))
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
    meter = v16.Meter()
    session_id = f"ag-v17-{scenario_name}-{arm}"
    before_lsp_pids = v16._snapshot_lsp_pids()

    daemon_sock: Path | None = None
    daemon_proc: subprocess.Popen[bytes] | None = None
    session_start_warmed = False
    daemon_reqs_served = 0

    if arm == "sj":
        daemon_sock = tmp_base / "ctx-daemon.sock"
        daemon_proc = _start_isolated_daemon(sock_path=daemon_sock, ws_root=ws_root, arm_env=arm_env)
        ss_res = _run_hook_stage(
            "session-start",
            {"cwd": str(ws_root), "session_id": session_id},
            ws_root=ws_root,
            arm_env=arm_env,
        )
        session_start_warmed = bool(ss_res.get("continue"))

    tools = make_tools_v17(
        arm=arm,
        ws_root=ws_root,
        arm_env=arm_env,
        session_id=session_id,
        meter=meter,
        ctx_client=ctx_client,
        daemon_sock=daemon_sock,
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
        "system_instructions": v16._build_system_instructions(arm),
        "capabilities": CapabilitiesConfig(
            enable_subagents=False,
            disabled_tools=disabled,
        ),
        "tools": tools,
        "policies": [policy.allow_all()],
        "retry_config": types.RetryConfig.benchmark(),
        "budget_config": types.BudgetConfig(
            max_model_calls=int(spec.get("max_model_calls", 24)),
            max_tool_calls=64,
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
    except Exception as exc:  # noqa: BLE001
        error_msg = f"{type(exc).__name__}: {exc}"
    finally:
        wall_s = time.monotonic() - wall_t0
        if daemon_sock is not None:
            try:
                st = ctx_daemon.daemon_status(socket_path=daemon_sock)
                daemon_reqs_served = int(st.get("fast_served", 0) or 0) + int(st.get("heavy_served", 0) or 0)
            except (OSError, ctx_daemon.DaemonError, ValueError):
                pass
            try:
                ctx_daemon.stop_daemon(socket_path=daemon_sock, timeout=2.0)
            except (OSError, ctx_daemon.DaemonError, ValueError):
                pass
        if daemon_proc is not None and daemon_proc.poll() is None:
            try:
                daemon_proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                daemon_proc.terminate()
                try:
                    daemon_proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    daemon_proc.kill()
        if daemon_sock is not None:
            daemon_sock.unlink(missing_ok=True)
        killed_brokers = v16._cleanup_new_lsp_brokers(ws_root, before_lsp_pids)

    passed, grade_detail = spec["grade"](ws_root, final_text)
    if error_msg:
        passed = False
        grade_detail = f"{error_msg}; {grade_detail}"

    uncached_tok = max(0, prompt_tok - cached_tok)
    usd = cost_usd(
        {
            "input": uncached_tok,
            "cache_read": cached_tok,
            "output": cand_tok + thoughts_tok,
        },
        effective_model,
    )
    byte_saved = meter.raw_tool_bytes - meter.delivered_tool_bytes
    byte_pct = (100.0 * byte_saved / meter.raw_tool_bytes) if meter.raw_tool_bytes > 0 else 0.0
    local_tool_ms = round(sum(c.latency_ms for c in meter.calls), 2)

    if not keep_tmp:
        shutil.rmtree(tmp_base, ignore_errors=True)

    return {
        "scenario": scenario_name,
        "arm": arm,
        "model": effective_model,
        "passed": bool(passed),
        "grade_detail": grade_detail,
        "wall_s": round(wall_s, 3),
        "local_tool_ms": local_tool_ms,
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
        "daemon_used": daemon_reqs_served > 0,
        "daemon_reqs_served": daemon_reqs_served,
        "session_start_warmed": session_start_warmed,
        "lsp_brokers_cleaned": killed_brokers,
        "calls": [asdict(c) for c in meter.calls],
        "final_excerpt": final_text[:500],
    }


def _load_v16_sj_rows() -> dict[str, dict[str, Any]]:
    if not V16_BASELINE_JSON.is_file():
        return {}
    try:
        doc = json.loads(V16_BASELINE_JSON.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    rows: dict[str, dict[str, Any]] = {}
    for item in doc.get("results", []):
        if item.get("arm") == "sj":
            local_ms = round(sum(float(c.get("latency_ms", 0.0)) for c in item.get("calls", [])), 2)
            rows[item["scenario"]] = {**item, "local_tool_ms": local_ms}
    return rows


def render_markdown(payload: dict[str, Any]) -> str:
    meta = payload["meta"]
    results: list[dict[str, Any]] = payload["results"]
    by_pair: dict[str, dict[str, dict[str, Any]]] = {}
    for row in results:
        by_pair.setdefault(row["scenario"], {})[row["arm"]] = row

    lines = [
        "# Antigravity SDK A/B: Naive vs Straitjacket v1.7.0",
        "",
        f"- **Date**: {meta['date']}",
        f"- **Model**: `{meta['model']}` (cache-aware pricing via `src/ctx/pricing.py`)",
        f"- **SDK / Python**: `google-antigravity {meta['ag_sdk_version']}`, Python {meta['python_version']}",
        f"- **Straitjacket**: `ctx-harness {meta['ctx_version']}` (`HEAD {meta['git_sha']}`)",
        f"- **LSP / Client**: `{meta['pyright_path'] or 'unavailable'}` + `{meta['ctx_client']}` (isolated per-arm `CTX_STATE_HOME` + `ctx daemon serve`)",
        (
            f"- **Scope**: `{meta['repeats']}` repeat per `(scenario, arm)` cell across {len(meta['scenarios'])} tasks; "
            "identical built-in host tools disabled so both arms route through identical metered Python tools. "
            "`sj` adds SessionStart LSP warmup, `ctx daemon serve` + Rust `ctx-client` on `shell`/`ctx_query`, "
            "non-import caller snippets, and exact json/v1 aggregates."
        ),
        "",
        "## Naive vs SJ (v1.7.0)",
        "",
        "| Scenario | Naive Pass | SJ Pass | Tool Delivered Bytes (Naive -> SJ) | Bytes Delta | Billed Tokens (Naive -> SJ) | Cost USD (Naive -> SJ) | Wall Time s (Naive -> SJ) | SJ Local ms | SJ Signals (`lsp`/`delta`/`dig`/`q`) |",
        "| --- | :---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]

    tot_n_b = tot_s_b = tot_n_t = tot_s_t = 0
    tot_n_u = tot_s_u = tot_n_w = tot_s_w = 0.0
    for sc_name in meta["scenarios"]:
        pair = by_pair.get(sc_name, {})
        n, s = pair.get("naive", {}), pair.get("sj", {})
        if not n or not s:
            continue
        nb, sb = n["delivered_tool_bytes"], s["delivered_tool_bytes"]
        nt, st = n["billed_total_tokens"], s["billed_total_tokens"]
        nu, su = n["cost_usd"], s["cost_usd"]
        nw, sw = n["wall_s"], s["wall_s"]
        tot_n_b += nb
        tot_s_b += sb
        tot_n_t += nt
        tot_s_t += st
        tot_n_u += nu
        tot_s_u += su
        tot_n_w += nw
        tot_s_w += sw
        b_delta = ((sb - nb) / nb * 100.0) if nb else 0.0
        sig = (
            f"lsp={s['lsp_cards_emitted']}, "
            f"delta={s['edit_delta_notes_emitted']}, "
            f"dig={s['digest_hits']}/pt={s['passthrough_hits']}, "
            f"q={s['ctx_query_calls']}"
        )
        lines.append(
            f"| `{sc_name}` | {'PASS' if n['passed'] else 'FAIL'} | {'PASS' if s['passed'] else 'FAIL'} "
            f"| {nb:,} -> {sb:,} | {b_delta:+.1f}% | {nt:,} -> {st:,} | ${nu:.5f} -> ${su:.5f} "
            f"| {nw:.2f} -> {sw:.2f} | {s['local_tool_ms']:.1f} | {sig} |"
        )

    tb_d = ((tot_s_b - tot_n_b) / tot_n_b * 100.0) if tot_n_b else 0.0
    tt_d = ((tot_s_t - tot_n_t) / tot_n_t * 100.0) if tot_n_t else 0.0
    tu_d = ((tot_s_u - tot_n_u) / tot_n_u * 100.0) if tot_n_u else 0.0
    tw_d = ((tot_s_w - tot_n_w) / tot_n_w * 100.0) if tot_n_w else 0.0
    lines.append(
        f"| **TOTAL ({len(meta['scenarios'])} pairs)** | - | - | **{tot_n_b:,} -> {tot_s_b:,}** | **{tb_d:+.1f}%** "
        f"| **{tot_n_t:,} -> {tot_s_t:,} ({tt_d:+.1f}%)** | **${tot_n_u:.5f} -> ${tot_s_u:.5f} ({tu_d:+.1f}%)** "
        f"| **{tot_n_w:.2f} -> {tot_s_w:.2f} ({tw_d:+.1f}%)** | - | - |"
    )

    v16_sj = _load_v16_sj_rows()
    shared = [s for s in ("quiet_flood", "json_audit", "lsp_refactor", "small_surgical") if s in by_pair and "sj" in by_pair[s] and s in v16_sj]
    if shared:
        lines.extend([
            "",
            "## SJ v1.6.0 vs SJ v1.7.0 (Shared 4 Baseline Scenarios)",
            "",
            "| Scenario | Delivered B (1.6 -> 1.7) | Billed Tokens (1.6 -> 1.7) | Cost USD (1.6 -> 1.7) | Wall s (1.6 -> 1.7) | Local Tool ms (1.6 -> 1.7) | `q` (1.6 -> 1.7) |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        s6_b = s7_b = s6_t = s7_t = 0
        s6_u = s7_u = s6_w = s7_w = s6_m = s7_m = 0.0
        for sc_name in shared:
            r6, r7 = v16_sj[sc_name], by_pair[sc_name]["sj"]
            s6_b += r6["delivered_tool_bytes"]
            s7_b += r7["delivered_tool_bytes"]
            s6_t += r6["billed_total_tokens"]
            s7_t += r7["billed_total_tokens"]
            s6_u += r6["cost_usd"]
            s7_u += r7["cost_usd"]
            s6_w += r6["wall_s"]
            s7_w += r7["wall_s"]
            s6_m += r6["local_tool_ms"]
            s7_m += r7["local_tool_ms"]
            lines.append(
                f"| `{sc_name}` | {r6['delivered_tool_bytes']:,} -> {r7['delivered_tool_bytes']:,} "
                f"| {r6['billed_total_tokens']:,} -> {r7['billed_total_tokens']:,} "
                f"| ${r6['cost_usd']:.5f} -> ${r7['cost_usd']:.5f} "
                f"| {r6['wall_s']:.2f} -> {r7['wall_s']:.2f} "
                f"| {r6['local_tool_ms']:.1f} -> {r7['local_tool_ms']:.1f} "
                f"| {r6['ctx_query_calls']} -> {r7['ctx_query_calls']} |"
            )
        du = ((s7_u - s6_u) / s6_u * 100.0) if s6_u else 0.0
        dt = ((s7_t - s6_t) / s6_t * 100.0) if s6_t else 0.0
        dm = ((s7_m - s6_m) / s6_m * 100.0) if s6_m else 0.0
        dw = ((s7_w - s6_w) / s6_w * 100.0) if s6_w else 0.0
        lines.append(
            f"| **TOTAL (4 shared)** | **{s6_b:,} -> {s7_b:,}** | **{s6_t:,} -> {s7_t:,} ({dt:+.1f}%)** "
            f"| **${s6_u:.5f} -> ${s7_u:.5f} ({du:+.1f}%)** | **{s6_w:.2f} -> {s7_w:.2f} ({dw:+.1f}%)** "
            f"| **{s6_m:.1f} -> {s7_m:.1f} ({dm:+.1f}%)** | - |"
        )

    lines.extend([
        "",
        "## Per-Arm Detailed Breakdown",
        "",
        "| Scenario | Arm | Tools (`sh`/`rd`/`gr`/`ed`/`q`) | Raw Tool B | Delivered B | Local ms | Daemon Reqs | Turns | Grader |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ])
    for r in results:
        tc = f"{r['shell_calls']}/{r['read_calls']}/{r['grep_calls']}/{r['edit_calls']}/{r['ctx_query_calls']}"
        lines.append(
            f"| `{r['scenario']}` | `{r['arm']}` | {tc} | {r['raw_tool_bytes']:,} | {r['delivered_tool_bytes']:,} "
            f"| {r['local_tool_ms']:.1f} | {r['daemon_reqs_served']} | {r['turn_count']} | {r['grade_detail']} |"
        )

    lines.extend([
        "",
        "## Caveats & Attribution Notes",
        "",
        "- Live LLM sampling (`n=1` per cell unless `--repeats > 1`) has natural turn-count and wall-time variance; deterministic local latency and exact-row digest fidelity are separately measured at `N=10` in `evals/v17-perf-2026-12-10.md`.",
    ])
    return "\n".join(lines)


async def main_async(argv: list[str] | None = None, *, git_sha: str = "unknown") -> int:
    parser = argparse.ArgumentParser(description="Run paired live v1.7.0 A/B on Google Antigravity SDK.")
    parser.add_argument(
        "--scenarios",
        default="large_repo_bugfix,code_review,json_audit,lsp_refactor,quiet_flood,small_surgical",
        help="Comma-separated scenario names",
    )
    parser.add_argument("--model", default=None, help="Override model (default: SDK gemini-4-hydrogen)")
    parser.add_argument("--repeats", type=int, default=1, help="Repeats per scenario pair")
    parser.add_argument("--timeout", type=float, default=180.0, help="Per-arm wall timeout in seconds")
    parser.add_argument("--out", default=None, help="Prefix path for .json and .md outputs")
    parser.add_argument("--json", dest="json_path", default=None, help="Write JSON report path")
    parser.add_argument("--markdown", dest="md_path", default=None, help="Write Markdown report path")
    parser.add_argument("--keep-tmp", action="store_true", help="Keep temporary per-arm workspaces")
    args = parser.parse_args(argv)

    if not os.environ.get("GEMINI_API_KEY"):
        print("Error: GEMINI_API_KEY is not set in environment", file=sys.stderr)
        return 2
    if not DEFAULT_CTX_CLIENT.is_file():
        print(f"Error: built ctx-client not found at {DEFAULT_CTX_CLIENT}", file=sys.stderr)
        return 2

    selected = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    unknown = [s for s in selected if s not in SCENARIOS_V17]
    if unknown:
        print(f"Error: unknown scenario(s): {unknown}. Valid: {list(SCENARIOS_V17)}", file=sys.stderr)
        return 2

    ag_ver = importlib.metadata.version("google-antigravity")
    ctx_ver = importlib.metadata.version("ctx-harness")
    ctx_client = str(DEFAULT_CTX_CLIENT)

    results: list[dict[str, Any]] = []
    for rep in range(1, max(1, args.repeats) + 1):
        for sc_name in selected:
            spec = SCENARIOS_V17[sc_name]
            for arm in ("naive", "sj"):
                print(f"[rep {rep}] running {sc_name} :: {arm} ...", flush=True)
                res = await _run_arm_async(
                    scenario_name=sc_name,
                    spec=spec,
                    arm=arm,
                    model_name=args.model,
                    timeout_s=args.timeout,
                    ctx_client=ctx_client,
                    keep_tmp=args.keep_tmp,
                )
                res["repeat"] = rep
                results.append(res)
                print(
                    f"  -> pass={res['passed']} delivered={res['delivered_tool_bytes']:,}B "
                    f"(raw={res['raw_tool_bytes']:,}B) tok={res['billed_total_tokens']:,} "
                    f"cost=${res['cost_usd']:.5f} wall={res['wall_s']:.2f}s "
                    f"local={res['local_tool_ms']:.1f}ms daemon={res['daemon_reqs_served']} "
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
            "ctx_client": ctx_client,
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
