"""Regression tests for scripts/check_swallowed_errors.py ratchet."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check_swallowed_errors.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("check_swallowed_errors", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_repo_swallowed_errors_ratchet_passes_and_wired_in_minimal_ci() -> None:
    res = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "PASS" in res.stdout
    baseline = json.loads(
        (ROOT / "scripts" / "swallowed_errors_baseline.json").read_text(encoding="utf-8")
    )
    assert baseline["schema"] == "ctx.swallowed_errors_baseline/v1"
    assert baseline["total"] == sum(baseline["files"].values())
    assert baseline["total"] > 0
    ci_yml = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    minimal_idx = ci_yml.find("\n  minimal:")
    assert minimal_idx != -1
    after_minimal = ci_yml[minimal_idx:]
    assert "scripts/check_swallowed_errors.py" in after_minimal


def test_planted_swallowed_broad_handlers_fail_ratchet(tmp_path) -> None:
    mod = _load_mod()
    pkg = tmp_path / "src" / "ctx"
    pkg.mkdir(parents=True)
    (pkg / "good.py").write_text(
        "def ok():\n"
        "    try:\n"
        "        return 1\n"
        "    except FileNotFoundError:\n"
        "        return None\n"
        "    except Exception:\n"
        "        raise\n",
        encoding="utf-8",
    )
    (pkg / "bad.py").write_text(
        "def oops():\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:\n"
        "        val = 'fallback'\n"
        "        return val\n"
        "def nested_raise_still_swallows():\n"
        "    try:\n"
        "        return 1\n"
        "    except BaseException:\n"
        "        def helper():\n"
        "            raise RuntimeError('nested')\n"
        "        return helper\n",
        encoding="utf-8",
    )
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps({"schema": "ctx.swallowed_errors_baseline/v1", "total": 0, "files": {}}),
        encoding="utf-8",
    )
    code, msgs = mod.check_ratchet(tmp_path, baseline)
    assert code == 1
    joined = "\n".join(msgs)
    assert "src/ctx/bad.py: swallowed-error count 2 exceeds baseline 0" in joined
    assert "good.py" not in joined


def test_fail_open_exemption_only_on_except_line_in_documented_modules(tmp_path) -> None:
    mod = _load_mod()
    for required in (
        "src/ctx/hook.py",
        "src/ctx/tooltelemetry.py",
        "src/ctx/route_telemetry.py",
        "src/ctx/setup_telemetry.py",
    ):
        assert mod.is_documented_fail_open(required)

    pkg = tmp_path / "src" / "ctx"
    pkg.mkdir(parents=True)
    (pkg / "hook.py").write_text(
        "def guard():\n"
        "    try:\n"
        "        return 'allow'\n"
        "    except Exception:  # fail-open: hook must not wedge host\n"
        "        return None\n",
        encoding="utf-8",
    )
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps({"schema": "ctx.swallowed_errors_baseline/v1", "total": 0, "files": {}}),
        encoding="utf-8",
    )
    code_ok, msgs_ok = mod.check_ratchet(tmp_path, baseline)
    assert code_ok == 0, msgs_ok

    # Comment on a body line rather than the except line does not exempt.
    (pkg / "hook.py").write_text(
        "def guard():\n"
        "    try:\n"
        "        return 'allow'\n"
        "    except Exception:\n"
        "        return None  # fail-open: wrong line\n",
        encoding="utf-8",
    )
    code_body_comment, msgs_body = mod.check_ratchet(tmp_path, baseline)
    assert code_body_comment == 1
    assert any("hook.py" in m and "exceeds baseline" in m for m in msgs_body)

    # Restore valid hook.py, then plant disallowed exemption in safegit.py.
    (pkg / "hook.py").write_text(
        "def guard():\n"
        "    try:\n"
        "        return 'allow'\n"
        "    except Exception:  # fail-open: hook must not wedge host\n"
        "        return None\n",
        encoding="utf-8",
    )
    (pkg / "safegit.py").write_text(
        "def run():\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:  # fail-open: should be refused here\n"
        "        return None\n",
        encoding="utf-8",
    )
    code_bad, msgs_bad = mod.check_ratchet(tmp_path, baseline)
    assert code_bad == 1
    assert any("safegit.py" in m and "fail-open exemption" in m for m in msgs_bad)


def test_update_flag_only_lowers_baseline(tmp_path) -> None:
    mod = _load_mod()
    pkg = tmp_path / "src" / "ctx"
    pkg.mkdir(parents=True)
    target = pkg / "sample.py"
    target.write_text(
        "def f():\n"
        "    try:\n"
        "        x = 1\n"
        "    except Exception:\n"
        "        return '', False\n"
        "    try:\n"
        "        y = 2\n"
        "    except BaseException:\n"
        "        pass\n",
        encoding="utf-8",
    )
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps(
            {
                "schema": "ctx.swallowed_errors_baseline/v1",
                "total": 2,
                "files": {"src/ctx/sample.py": 2},
            }
        ),
        encoding="utf-8",
    )
    # Removing one swallowed handler lowers baseline via --update
    target.write_text(
        "def f():\n"
        "    try:\n"
        "        x = 1\n"
        "    except Exception:\n"
        "        return '', False\n",
        encoding="utf-8",
    )
    code_dn, _ = mod.check_ratchet(tmp_path, baseline, update=True)
    assert code_dn == 0
    doc = json.loads(baseline.read_text(encoding="utf-8"))
    assert doc["files"] == {"src/ctx/sample.py": 1}
    assert doc["total"] == 1

    # Adding another back exceeds baseline and --update refuses without editing
    target.write_text(
        target.read_text(encoding="utf-8")
        + "def g():\n    try:\n        z = 3\n    except:\n        log = 'swallowed'\n",
        encoding="utf-8",
    )
    code_up, msgs_up = mod.check_ratchet(tmp_path, baseline, update=True)
    assert code_up == 1
    assert any("exceeds baseline" in m for m in msgs_up)
    doc_after = json.loads(baseline.read_text(encoding="utf-8"))
    assert doc_after["files"] == {"src/ctx/sample.py": 1}
