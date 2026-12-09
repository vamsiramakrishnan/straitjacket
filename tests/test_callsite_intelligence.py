"""Tests for AST call-site search lifting and pytest traceback locus hydration."""

from __future__ import annotations

from pathlib import Path

from conftest import make_store, make_ws
from ctx.callgraph import context_neighbors
from ctx.digest import digest_output, render_run_digest
from ctx.digest.base import DigestContext, StreamView
from ctx.digest.searchprof import SearchProfile


def _make_sample_repo(root: Path) -> Path:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    secret_gh = "ghp_" + ("X" * 36)
    (root / "src" / "validator.py").write_text(
        "def validate_card(card_id: str) -> bool:\n"
        "    if not card_id:\n"
        "        return False\n"
        "    return len(card_id) >= 4\n",
        encoding="utf-8",
    )
    (root / "src" / "billing.py").write_text(
        "from src.validator import validate_card\n\n"
        "class InvoiceEngine:\n"
        "    def charge_customer(self, card_id: str, amount: int) -> bool:\n"
        f"        fallback = \"{secret_gh}\"\n"
        "        if validate_card(card_id):\n"
        "            return amount > 0\n"
        "        return bool(fallback and False)\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_billing.py").write_text(
        "from src.billing import InvoiceEngine\n\n"
        "def test_charge_customer():\n"
        "    eng = InvoiceEngine()\n"
        "    assert eng.charge_customer('4242', 10) is True\n",
        encoding="utf-8",
    )
    (root / ".env").write_text("PROD_PASSWORD=super_secret_env_val\n", encoding="utf-8")
    return root


def test_callsite_lifting_ranks_roles_confines_paths_and_redacts_secrets(
    state_home, workspace_dir
) -> None:
    _make_sample_repo(workspace_dir)
    ws = make_ws(workspace_dir)
    store = make_store(ws)

    # Deliberately order noise/test/import/traversal/secret hits BEFORE real definition & call!
    raw_matches = "\n".join([
        "../../etc/passwd:1:root:x:0:0:root",
        ".env:1:PROD_PASSWORD=super_secret_env_val",
        "src/billing.py:1:from src.validator import validate_card",
        "tests/test_billing.py:1:from src.billing import InvoiceEngine",
        "tests/test_billing.py:3:def test_charge_customer():",
        "tests/test_billing.py:5:    assert eng.charge_customer('4242', 10) is True",
        "src/billing.py:6:        if validate_card(card_id):",
        "src/billing.py:5:        fallback = 'ghp_FAKE'",
        "src/validator.py:1:def validate_card(card_id: str) -> bool:",
        "src/validator.py:2:    if not card_id:",
        "src/validator.py:3:        return False",
        "src/validator.py:4:    return len(card_id) >= 4",
        "src/billing.py:4:    def charge_customer(self, card_id: str, amount: int) -> bool:",
    ]) + "\n"

    dig, rid = digest_output(store, ws, "Bash", raw_matches, argv=["rg", "-n", "validate_card", "."])
    assert "profile=search/v1" in dig
    assert "roles (exact):" in dig
    assert "call sites (" in dig
    assert "validate_card" in dig
    assert "InvoiceEngine.charge_customer" in dig

    # Definition appears before test/import.
    assert dig.index("[definition]") < dig.index("[import]")
    # Credential files & secrets must never appear unredacted; path traversal never read.
    assert "super_secret_env_val" not in dig
    assert "/etc/passwd" not in dig
    assert ("ghp_" + ("X" * 36)) not in dig

    # Focus shifts matching call site cleanly.
    manifest = store.get_manifest(rid)
    focused, _ = render_run_digest(store, ws, manifest, focus="charge_customer")
    assert "charge_customer" in focused
    # Ensure cold workspace did NOT eagerly build a full callgraph index.
    graphs_dir = store.root / "indexes" / "callgraph" / "graphs"
    assert not graphs_dir.exists() or not any(p.is_file() for p in graphs_dir.iterdir())


def test_callsite_attaches_warm_callgraph_callers_only_when_cached(
    state_home, workspace_dir
) -> None:
    _make_sample_repo(workspace_dir)
    ws = make_ws(workspace_dir)
    store = make_store(ws)

    # Warm the callgraph explicitly for the repo.
    context_neighbors(store, ws, [("src/validator.py", 1)], limit=4)
    graphs_dir = store.root / "indexes" / "callgraph" / "graphs"
    assert graphs_dir.is_dir() and any(p.is_file() for p in graphs_dir.iterdir())

    raw_matches = "\n".join(
        ["src/validator.py:1:def validate_card(card_id: str) -> bool:"]
        + ["src/billing.py:1:from src.validator import validate_card"] * 12
    ) + "\n"
    dig, _ = digest_output(store, ws, "Bash", raw_matches, argv=["rg", "-n", "validate_card", "."])
    assert "callers:" in dig
    assert "charge_customer" in dig


def test_synthetic_search_without_disk_files_preserves_top_matches(
    state_home, workspace_dir
) -> None:
    ws = make_ws(workspace_dir)
    out = "\n".join(f"ghost_{i}.py:{i + 1}: def fn_{i}(): pass" for i in range(14)) + "\n"
    ov = StreamView("stdout", len(out), 14, "text/plain", out, True)
    ev = StreamView("stderr", 0, 0, "text/plain", "", True)
    man = {
        "argv": ["rg", "-n", "fn", "."],
        "cwd": ".",
        "shell": False,
        "result": {"exitCode": 0},
        "streams": {"stdout": {"bytes": ov.bytes, "lines": ov.lines}, "stderr": {"bytes": 0, "lines": 0}},
    }
    ctx = DigestContext(ws=ws, manifest=man, stdout=ov, stderr=ev, store=None)
    prof = SearchProfile()
    assert prof.detect(ctx)
    rendered = prof.render(ctx)
    assert "top matches:" in rendered
    assert "call sites (" not in rendered


def test_pytest_failure_hydrates_real_traceback_locus_and_skips_synthetic(
    state_home, workspace_dir
) -> None:
    (workspace_dir / "tests").mkdir(parents=True, exist_ok=True)
    test_file = workspace_dir / "tests" / "test_sample_real.py"
    test_file.write_text(
        "def compute_total(x: int) -> int:\n"
        "    return x + 1\n\n"
        "def test_total_fail():\n"
        "    got = compute_total(2)\n"
        "    assert got == 99\n",
        encoding="utf-8",
    )
    ws = make_ws(workspace_dir)
    store = make_store(ws)

    pytest_fail_out = (
        "============================= test session starts ==============================\n"
        "=================================== FAILURES ===================================\n"
        "_______________________________ test_total_fail ________________________________\n\n"
        "    def test_total_fail():\n"
        "        got = compute_total(2)\n"
        ">       assert got == 99\n"
        "E       AssertionError: assert 3 == 99\n\n"
        "tests/test_sample_real.py:6: AssertionError\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_sample_real.py::test_total_fail - AssertionError: assert 3 == 99\n"
        "============================== 1 failed in 0.05s ===============================\n"
    )
    dig, _ = digest_output(store, ws, "Bash", pytest_fail_out, is_error=True, argv=["pytest"])
    assert "profile=pytest/v2" in dig
    assert "failure loci:" in dig
    assert "in test_total_fail" in dig
    assert "got = compute_total(2)" in dig

    # Synthetic missing file path must not add failure loci.
    ghost_out = pytest_fail_out.replace("tests/test_sample_real.py", "tests/does_not_exist.py")
    dig_ghost, _ = digest_output(store, ws, "Bash", ghost_out, is_error=True, argv=["pytest"])
    assert "profile=pytest/v2" in dig_ghost
    assert "failure loci:" not in dig_ghost
