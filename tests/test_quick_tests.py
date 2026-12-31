"""``[tests] quick``: the tests an edit reaches, then the whole suite once (ctx.quicktests)."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ctx.quicktests import PLUGIN_DIR

HAS_TESTMON = importlib.util.find_spec("testmon") is not None
needs_testmon = pytest.mark.skipif(not HAS_TESTMON, reason="pytest-testmon is an optional tool of the project under test")
SAID = "ctx quick tests: "
SHOWN = "quick tests: "  # a digest drops the "ctx"


@pytest.fixture()
def project(tmp_path):
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "app.py").write_text("def a():\n    return 1\n\n\ndef b():\n    return 2\n")
    (root / "tests" / "test_a.py").write_text("import app\n\n\ndef test_a():\n    assert app.a() < 5\n")
    (root / "tests" / "test_b.py").write_text(
        "import pathlib\nimport app\n\n\ndef test_b():\n    assert app.b() == 2\n\n\n"
        "def test_data():\n    assert pathlib.Path('data.txt').read_text() == 'ok'\n")
    (root / "data.txt").write_text("ok")
    (root / "pytest.ini").write_text("[pytest]\npythonpath = .\n")
    (root / "ctx.toml").write_text("version = 1\n[tests]\nquick = true\nquick_min_seconds = 0\n")
    return root


def run(root, *args, tail=None, shell=None, extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "CTX_QUICK", "TESTMON"))}
    env |= {"PYTHONPATH": str(Path(__file__).parent.parent / "src"), "PYTHONDONTWRITEBYTECODE": "1",
            "CTX_STATE_HOME": str(root.parent / "state"), **(extra or {})}
    command = ["--shell", "--", shell] if shell else ["--", sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args]
    p = subprocess.run([sys.executable, "-m", "ctx", "run", *command], cwd=root, env=env, capture_output=True, text=True,
                       timeout=120, check=False)
    return p.returncode, p.stdout + p.stderr


@needs_testmon
def test_an_edit_runs_what_it_reaches_then_the_same_command_runs_everything(project):
    rc, first = run(project)
    assert rc == 0 and "3 passed" in first and SHOWN not in first
    (project / "app.py").write_text((project / "app.py").read_text().replace("return 1", "return 3"))
    rc, quick = run(project)
    assert rc == 0 and "ran 1 of about 3 tests" in quick and "Not a full run" in quick
    rc, full = run(project)
    assert rc == 0 and "full run" in full and "Everything passed" in full
    rc, again = run(project)
    assert rc == 0 and "No change seen since the full suite passed" in again and "crashed" not in again
    assert "full run" in run(project)[1]      # asked once more: every test, whatever was seen


@needs_testmon
def test_a_failure_the_quick_pass_cannot_see_is_found_by_the_full_run(project):
    run(project)
    (project / "data.txt").write_text("broken")
    _, quick = run(project)
    assert "Not a full run" in quick          # never "everything passed"
    rc, full = run(project)
    assert rc != 0 and "test_data" in full


@needs_testmon
def test_a_failing_quick_pass_never_leads_to_the_full_run(project):
    run(project)
    (project / "app.py").write_text((project / "app.py").read_text().replace("return 2", "return 9"))
    for _ in range(2):
        rc, out = run(project)
        assert rc != 0 and "1 failed" in out and "Not a full run" in out


@needs_testmon
def test_a_test_that_always_failed_does_not_keep_the_full_run_away(project):
    (project / "tests" / "test_old.py").write_text("def test_old():\n    assert False\n")
    run(project)
    (project / "app.py").write_text((project / "app.py").read_text().replace("return 1", "return 3"))
    rc, quick = run(project)
    assert rc != 0 and "ran 2 of about 4" in quick
    rc, full = run(project)
    assert rc != 0 and "full run" in full and "complete result" in full


@needs_testmon
def test_an_edit_between_the_two_runs_starts_over(project):
    run(project)
    src = project / "app.py"
    src.write_text(src.read_text().replace("return 1", "return 3"))
    run(project)
    src.write_text(src.read_text().replace("return 3", "return 4"))
    assert "ran 1 of about 3" in run(project)[1]


@needs_testmon
def test_the_warning_survives_a_pipe(project):
    line = f"{sys.executable} -m pytest -q -p no:cacheprovider 2>&1 | tail -1"
    run(project, shell=line)
    (project / "app.py").write_text((project / "app.py").read_text().replace("return 1", "return 3"))
    assert "Not a full run" in run(project, shell=line)[1]


@needs_testmon
@pytest.mark.parametrize("args", [["tests/test_a.py::test_a"], ["-k", "test_a"], ["-ktest_a"], ["--collect-only"]])
def test_tests_asked_for_by_name_run_as_asked(project, args):
    run(project)
    assert SHOWN not in run(project, *args)[1]


@needs_testmon
@pytest.mark.parametrize("folder", [".fixtures", "build", "dist"])
def test_a_changed_data_file_in_any_folder_brings_the_full_run_back(project, folder):
    (project / folder).mkdir()
    (project / folder / "input.json").write_text("1")
    (project / "tests" / "test_fix.py").write_text(
        f"import pathlib\n\n\ndef test_fix():\n    assert pathlib.Path('{folder}/input.json').read_text() == '1'\n")
    assert run(project)[0] == 0               # the whole suite passed
    (project / folder / "input.json").write_text("2")
    assert "No change seen" not in run(project)[1]
    rc, full = run(project)
    assert rc != 0 and "full run" in full and "test_fix" in full


@needs_testmon
def test_a_change_it_cannot_see_still_gets_the_full_run(project):
    shared = project.parent / "shared"
    shared.mkdir()
    (shared / "input.json").write_text("1")
    (project / "fixtures").symlink_to(shared, target_is_directory=True)
    (project / "tests" / "test_link.py").write_text(
        "import pathlib\n\n\ndef test_link():\n    assert pathlib.Path('fixtures/input.json').read_text() == '1'\n")
    assert run(project)[0] == 0
    (shared / "input.json").write_text("2")
    run(project)
    rc, full = run(project)
    assert rc != 0 and "full run" in full and "test_link" in full


@needs_testmon
def test_output_written_into_the_project_does_not_keep_the_full_run_away(project):
    line = f"{sys.executable} -m pytest -q -p no:cacheprovider > pytest.log; tail -1 pytest.log"
    run(project, shell=line)
    (project / "app.py").write_text((project / "app.py").read_text().replace("return 1", "return 3"))
    assert "ran 1 of about 3" in run(project, shell=line)[1]
    assert "full run" in run(project, shell=line)[1]


@needs_testmon
def test_a_data_file_edited_after_a_quick_run_goes_straight_to_the_full_run(project):
    run(project)
    (project / "app.py").write_text((project / "app.py").read_text().replace("return 1", "return 3"))
    assert "ran 1 of about 3" in run(project)[1]
    (project / "data.txt").write_text("broken")
    rc, full = run(project)
    assert rc != 0 and "full run" in full and "test_data" in full


@needs_testmon
def test_ctx_s_own_notes_are_not_a_change(project):
    from ctx.sessiondir import LEDGER_DIR_NAME

    run(project)
    (project / LEDGER_DIR_NAME).mkdir(exist_ok=True)
    (project / LEDGER_DIR_NAME / "note").write_text("1")
    assert "No change seen" in run(project)[1]


@needs_testmon
def test_options_from_the_environment_or_the_configuration_count(project):
    run(project)
    assert SHOWN not in run(project, extra={"PYTEST_ADDOPTS": "-k test_a"})[1]
    (project / "pytest.ini").write_text("[pytest]\npythonpath = .\naddopts = -k test_a\n")
    assert SHOWN not in run(project)[1]


@needs_testmon
def test_a_marker_in_the_configuration_defines_the_suite(project):
    (project / "pytest.ini").write_text("[pytest]\npythonpath = .\nmarkers = slow\naddopts = -m 'not slow'\n")
    (project / "tests" / "test_slow.py").write_text("import pytest\n\n\n@pytest.mark.slow\ndef test_slow():\n    assert False\n")
    assert run(project)[0] == 0
    (project / "app.py").write_text((project / "app.py").read_text().replace("return 1", "return 3"))
    assert "ran 1 of about 3" in run(project)[1]
    rc, full = run(project)
    assert rc == 0 and "full run, 3 tests. Everything passed" in full


@needs_testmon
def test_a_flag_of_the_project_has_its_own_record_and_display_options_do_not(project):
    (project / "conftest.py").write_text("def pytest_addoption(parser):\n    parser.addoption('--runslow', action='store_true')\n")
    (project / "tests" / "test_slow.py").write_text(
        "import pytest\n\n\ndef test_slow(request):\n    if not request.config.getoption('--runslow'):\n"
        "        pytest.skip()\n    assert False\n")
    assert run(project)[0] == 0
    rc, out = run(project, "--runslow")
    assert rc != 0 and "No change seen" not in out
    assert "No change seen" in run(project, "--tb=short", "-x", "--maxfail", "3", "-rA")[1]


@needs_testmon
def test_a_fast_suite_is_left_alone(project):
    (project / "ctx.toml").write_text("version = 1\n[tests]\nquick = true\n")
    run(project)
    (project / "app.py").write_text((project / "app.py").read_text().replace("return 1", "return 3"))
    out = run(project)[1]
    assert SHOWN not in out and "3" in out


@needs_testmon
def test_a_testmon_crash_turns_it_off(project):
    # testmon 2.4.2 cannot store code compiled under a name with no extension (jinja templates do this).
    (project / "tests" / "test_c.py").write_text(
        "import os\n\n\ndef test_c():\n    exec(compile('x = 1', os.path.abspath('template'), 'exec'))\n")
    outs = [run(project)[1] for _ in range(2)]
    if "testmon failed" in outs[0]:           # a later testmon may not crash
        assert SHOWN not in outs[1]


@needs_testmon
def test_a_pytest_started_by_a_test_is_an_ordinary_one(project):
    (project / "tests" / "test_env.py").write_text(
        "import os\n\n\ndef test_env():\n    assert not [k for k in os.environ if k.startswith(('CTX_QUICK', 'TESTMON'))]\n"
        "    assert 'ctx_quick' not in os.environ.get('PYTEST_ADDOPTS', '')\n"
        "    assert 'pytest_quick' not in os.environ.get('PYTHONPATH', '')\n")
    rc, out = run(project)
    assert rc == 0, out


def test_without_testmon_the_run_is_normal_and_says_why(project):
    rc, out = run(project, "-p", "no:pytest-testmon")
    assert rc == 0 and ("3 passed" in out or "passed 3" in out) and "pytest-testmon is not installed" in out


def test_off_by_default_and_the_environment_is_put_back(project, monkeypatch):
    from ctx.config import load_config
    from ctx.quicktests import quick_tests
    from ctx.workspace import resolve_workspace

    monkeypatch.setenv("CTX_STATE_HOME", str(project.parent / "state"))
    monkeypatch.setenv("PYTEST_ADDOPTS", "-x")
    before = dict(os.environ)
    with quick_tests(resolve_workspace(str(project))):
        assert os.environ["PYTEST_ADDOPTS"] == "-pctx_quick_tests -x"
        assert str(PLUGIN_DIR) in os.environ["PYTHONPATH"]
    assert dict(os.environ) == before
    for text in ("version = 1\n", "version = 1\ntests = 3\n", "version = 1\n[tests]\nquick = \"yes\"\n"):
        (project / "ctx.toml").write_text(text)
        assert load_config(project).tests.quick is False
        with quick_tests(resolve_workspace(str(project))):
            assert dict(os.environ) == before


def test_the_digest_keeps_the_warning():
    from ctx.digest.pytestprof import quick_tests_line

    assert quick_tests_line(["1 passed in 0.1s", SAID + "ran 1 of about 9 tests"]) == ["  quick tests: ran 1 of about 9 tests"]
    assert quick_tests_line(["1 passed in 0.1s"]) == []
    assert json.dumps(quick_tests_line([]))
