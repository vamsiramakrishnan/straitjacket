"""Every MUST in spec/ACCEPTANCE.md names its enforcing test, or says why none exists.

The eval gate is `test_the_real_repo_map_is_complete_and_current`: it runs the
same check CI runs in scripts/check_docs_facts.py against this tree. The other
cases drive the checker on synthetic roots so each failure mode has its own
proof that it is caught, without any model, binary or network.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("check_docs_facts", ROOT / "scripts" / "check_docs_facts.py")
facts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(facts)

ACCEPTANCE = """\
# Acceptance

## Alpha

- [A-ONE-1] MUST do the first thing.
- [A-ONE-2] MUST do the second thing.

## Quality evaluation

Prose that is not a MUST bullet.
"""

TEST_FILE = """\
def test_first():
    pass


class TestGroup:
    def test_second(self):
        pass
"""


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _map(**kw) -> dict:
    base = {
        "tests": {
            "A-ONE-1": ["tests/test_x.py::test_first"],
            "A-ONE-2": ["tests/test_x.py::TestGroup::test_second"],
        },
        "gaps": {},
    }
    base.update(kw)
    return base


@pytest.fixture()
def root(tmp_path):
    _write(tmp_path, "spec/ACCEPTANCE.md", ACCEPTANCE)
    _write(tmp_path, "spec/acceptance-map.json", json.dumps(_map()))
    _write(tmp_path, "tests/test_x.py", TEST_FILE)
    return tmp_path


def _set_map(root: Path, mapping: dict) -> None:
    _write(root, "spec/acceptance-map.json", json.dumps(mapping))


def test_a_clean_synthetic_root_passes_and_resolves_class_methods(root):
    assert facts.acceptance_failures(root) == []
    assert "tests/test_x.py::TestGroup::test_second" in facts.test_nodes(root)


def test_removing_a_mapped_test_function_fails(root):
    _write(root, "tests/test_x.py", TEST_FILE.replace("def test_first", "def helper_first"))
    assert facts.acceptance_failures(root) == [
        "A-ONE-1: mapped test tests/test_x.py::test_first does not exist."
    ]


def test_adding_an_unmapped_must_fails(root):
    _write(root, "spec/ACCEPTANCE.md", ACCEPTANCE.replace(
        "## Quality", "- [A-ONE-3] MUST do the third thing.\n\n## Quality"))
    assert facts.acceptance_failures(root) == [
        "A-ONE-3: MUST is in neither tests nor gaps of spec/acceptance-map.json."
    ]


def test_a_must_bullet_without_an_id_fails(root):
    _write(root, "spec/ACCEPTANCE.md", ACCEPTANCE.replace(
        "## Quality", "- MUST do an unnumbered thing.\n\n## Quality"))
    failures = facts.acceptance_failures(root)
    assert len(failures) == 1 and "without an [A-XXX-n] id" in failures[0]


@pytest.mark.parametrize("bullet", [
    "* [A-ONE-3] MUST use a star marker.",
    "+ [A-ONE-3] MUST use a plus marker.",
    "- [A-ONE-3]  MUST have two spaces.",
    "  - [A-ONE-3] MUST be an indented sub-bullet.",
    "\t- [A-ONE-3] MUST be a tab-indented sub-bullet.",
    "- [A-ONE-3] The runtime MUST not lead with the keyword.",
    "- **MUST** be bold.",
    "- MUST be unnumbered.",
    "1. MUST be a numbered item.",
    "  2) [A-ONE-3] MUST be an indented paren-numbered item.",
    "| a | MUST |",
])
def test_off_format_must_bullets_are_flagged(root, bullet):
    _write(root, "spec/ACCEPTANCE.md", ACCEPTANCE.replace("## Quality", bullet + "\n\n## Quality"))
    failures = facts.acceptance_failures(root)
    assert any("without an [A-XXX-n] id" in f and "strict" in f for f in failures), failures


def test_an_acceptance_file_with_no_must_ids_fails(root):
    _write(root, "spec/ACCEPTANCE.md", "# Acceptance\n\nNo bullets here.\n")
    _set_map(root, {"tests": {}, "gaps": {}})
    failures = facts.acceptance_failures(root)
    assert any("no `- [A-XXX-n] MUST` ids found" in f for f in failures), failures


def test_prose_lines_mentioning_must_are_not_bullets(root):
    _write(root, "spec/ACCEPTANCE.md", ACCEPTANCE.replace(
        "## Quality", "A paragraph where the release MUST be green.\n\n## Quality"))
    assert facts.acceptance_failures(root) == []


def test_a_duplicate_id_fails(root):
    _write(root, "spec/ACCEPTANCE.md", ACCEPTANCE.replace("A-ONE-2", "A-ONE-1"))
    failures = facts.acceptance_failures(root)
    assert any("A-ONE-1 is used by more than one" in f for f in failures)


def test_a_stale_map_id_fails(root):
    _set_map(root, _map(gaps={"A-GONE-9": "the MUST was deleted"}))
    assert facts.acceptance_failures(root) == [
        "A-GONE-9: in spec/acceptance-map.json but no such MUST id in spec/ACCEPTANCE.md (stale)."
    ]


def test_an_id_in_both_tests_and_gaps_fails(root):
    _set_map(root, _map(gaps={"A-ONE-1": "also claimed untested"}))
    assert facts.acceptance_failures(root) == [
        "A-ONE-1: listed in both tests and gaps of spec/acceptance-map.json; choose one."
    ]


@pytest.mark.parametrize("reason", ["", "   ", None])
def test_an_empty_gap_reason_fails(root, reason):
    mapping = _map(gaps={"A-ONE-2": reason})
    del mapping["tests"]["A-ONE-2"]
    _set_map(root, mapping)
    assert facts.acceptance_failures(root) == ["A-ONE-2: gaps entry needs a non-empty reason."]


def test_a_real_gap_reason_is_accepted(root):
    mapping = _map(gaps={"A-ONE-2": "nothing fault-injects this yet"})
    del mapping["tests"]["A-ONE-2"]
    _set_map(root, mapping)
    assert facts.acceptance_failures(root) == []


def test_an_empty_test_list_fails(root):
    mapping = _map()
    mapping["tests"]["A-ONE-1"] = []
    _set_map(root, mapping)
    assert facts.acceptance_failures(root) == [
        "A-ONE-1: tests entry must be a non-empty list of node ids."
    ]


@pytest.mark.parametrize("node", [
    "tests/test_x.py",
    "test_x.py::test_first",
    "tests/test_x.py::test_first[param]",
    "tests/test_x.py::Group::test_second",
])
def test_a_malformed_node_id_fails(root, node):
    mapping = _map()
    mapping["tests"]["A-ONE-1"] = [node]
    _set_map(root, mapping)
    failures = facts.acceptance_failures(root)
    assert len(failures) == 1 and "malformed node id" in failures[0]


def test_a_missing_map_file_fails(root):
    (root / "spec" / "acceptance-map.json").unlink()
    failures = facts.acceptance_failures(root)
    assert failures == ["spec/acceptance-map.json: missing; every MUST id needs a test or a stated gap."]


def test_failure_order_is_deterministic(root):
    _set_map(root, {"tests": {"A-ONE-2": ["tests/test_x.py::test_gone"], "A-ZZZ-1": ["tests/test_x.py::test_first"]},
                    "gaps": {"A-AAA-1": "stale"}})
    first = facts.acceptance_failures(root)
    assert first == sorted(first) and len(first) == 4
    assert first == facts.acceptance_failures(root)


def test_test_count_shares_the_walker_with_test_nodes(root):
    assert facts.test_count(root) == len(facts.test_nodes(root)) == 2


def test_the_real_repo_map_is_complete_and_current():
    """The named gate: fails with the message that names the stale or missing id."""
    assert facts.acceptance_failures(ROOT) == []


def test_docs_have_no_stale_src_ctx_module_counts(tmp_path) -> None:
    import importlib.util
    from pathlib import Path
    import subprocess
    import sys

    root = Path(__file__).resolve().parent.parent
    script = root / "scripts" / "check_docs_facts.py"
    spec = importlib.util.spec_from_file_location("check_docs_facts", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._check_module_count_claims() == []
    contributing = (root / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "~60 modules" not in contributing

    (tmp_path / "src" / "ctx").mkdir(parents=True)
    (tmp_path / "src" / "ctx" / "a.py").write_text("", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "CONTRIBUTING.md").write_text(
        "`src/ctx/` has ~60 modules.\n", encoding="utf-8"
    )
    errs = mod._check_module_count_claims(tmp_path)
    assert errs and "~60 modules" in errs[0]

    res = subprocess.run(
        [sys.executable, str(script)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
