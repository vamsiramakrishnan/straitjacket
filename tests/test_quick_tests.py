"""``[tests] quick``: the tests an edit reaches first, then the rest (ctx.quicktests)."""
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


def edit(root, old, new, file="app.py"):
    f = root / file
    text = f.read_text()
    assert old in text
    f.write_text(text.replace(old, new))


@needs_testmon
def test_after_an_edit_the_tests_it_reaches_run_first_and_the_rest_follow(project):
    rc, first = run(project)
    assert rc == 0 and "recorded" in first
    edit(project, "return 1", "return 3")
    rc, out = run(project, "-v")
    assert rc == 0 and "all 3 tests ran, the 1 this change can reach first" in out
    rc, out = run(project)
    assert rc == 0 and "all 3 tests ran" in out      # every green result is the whole suite's


@needs_testmon
def test_a_failure_there_ends_the_run_and_says_what_was_left_out(project):
    run(project)
    edit(project, "return 2", "return 9")
    for _ in range(2):
        rc, out = run(project)
        assert rc != 0 and "1 of the 1 tests this change can reach failed, so the other 2 were not run" in out
        assert "test_b" in out and "test_a" not in out
    edit(project, "return 9", "return 2")
    assert run(project)[0] == 0


@needs_testmon
def test_what_testmon_cannot_see_is_found_in_the_same_run(project):
    run(project)
    edit(project, "return 1", "return 3")
    (project / "data.txt").write_text("broken")
    rc, out = run(project)
    assert rc != 0 and "test_data" in out and "all 3 tests ran" in out


@needs_testmon
def test_a_test_that_always_failed_does_not_keep_the_rest_from_running(project):
    (project / "tests" / "test_old.py").write_text("def test_old():\n    assert False\n")
    run(project)
    edit(project, "return 1", "return 3")
    rc, out = run(project)
    assert rc != 0 and "all 4 tests ran" in out
    edit(project, "return 2", "return 9")
    assert "were not run" in run(project)[1]


@needs_testmon
def test_a_run_of_one_folder_keeps_what_is_known_about_the_others(project):
    (project / "tests" / "test_old.py").write_text("def test_old():\n    assert False\n")
    (project / "tests" / "deep").mkdir()
    (project / "tests" / "deep" / "test_d.py").write_text("import app\n\n\ndef test_d():\n    assert app.a() < 5\n")
    run(project)
    edit(project, "return 1", "return 3")
    rc, out = run(project, "tests/deep")
    assert rc == 0 and "all 1 tests ran" in out
    rc, out = run(project)
    assert rc != 0 and "all 5 tests ran" in out


@needs_testmon
def test_one_recording_serves_every_way_of_asking_for_the_suite(project):
    run(project)
    edit(project, "return 2", "return 9")
    for args in (["tests"], ["--tb=short", "-rA"], ["tests", "-p", "no:randomly"]):
        assert "the other 2 were not run" in run(project, *args)[1]


@needs_testmon
def test_a_new_test_counts_as_reached(project):
    run(project)
    (project / "tests" / "test_new.py").write_text("def test_new():\n    assert False\n")
    rc, out = run(project)
    assert rc != 0 and "1 of the 1 tests this change can reach failed, so the other 3" in out


@needs_testmon
def test_a_part_of_the_suite_is_never_recorded_as_the_whole(project):
    (project / "tests" / "deep").mkdir()
    (project / "tests" / "deep" / "test_d.py").write_text("def test_d():\n    pass\n")
    for part in ("tests/deep", "tests/test_a.py"):
        assert SHOWN not in run(project, part)[1]
    assert "recorded" in run(project)[1]


@needs_testmon
def test_a_recording_run_that_was_killed_is_not_tried_again(project):
    slow = project / "tests" / "test_z.py"
    slow.write_text("import os\n\n\ndef test_z():\n    os._exit(9)\n")
    run(project)
    slow.unlink()
    rc, out = run(project)
    assert rc == 0 and "did not finish" in out
    assert SHOWN not in run(project)[1]


@needs_testmon
def test_the_message_survives_a_pipe(project):
    line = f"{sys.executable} -m pytest -q -p no:cacheprovider 2>&1 | tail -1"
    run(project, shell=line)
    edit(project, "return 2", "return 9")
    assert "were not run" in run(project, shell=line)[1]


def test_claude_code_gets_it_through_its_environment_file(project):
    """Its commands run as typed, so nothing else would switch this on there."""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent / "src"), "CTX_STATE_HOME": str(project.parent / "state"),
           "CLAUDE_ENV_FILE": str(project.parent / "env.sh")}
    said = json.dumps({"hook_event_name": "SessionStart", "source": "startup", "session_id": "s", "cwd": str(project)})

    def start():
        subprocess.run([sys.executable, "-m", "ctx", "hook", "claude-code", "session-start"], cwd=project, env=env, input=said,
                       text=True, capture_output=True, check=True, timeout=60)

    start()
    shell = f". {project.parent}/env.sh; echo \"$PYTEST_ADDOPTS|$PYTHONPATH|$CTX_QUICK_TESTS\""
    out = subprocess.run(["sh", "-c", shell], env={"PATH": os.environ["PATH"], "PYTEST_ADDOPTS": "-x"}, capture_output=True, text=True, check=True).stdout
    assert out.startswith(f"-pctx_quick_tests -x|{PLUGIN_DIR}|") and out.strip().endswith("quick-tests")
    (project.parent / "env.sh").unlink()
    (project / "ctx.toml").write_text("version = 1\n")
    start()
    assert not (project.parent / "env.sh").exists()


@needs_testmon
def test_a_marker_in_the_configuration_defines_the_suite(project):
    (project / "pytest.ini").write_text("[pytest]\npythonpath = .\nmarkers = slow\naddopts = -m 'not slow'\n")
    (project / "tests" / "test_slow.py").write_text("import pytest\n\n\n@pytest.mark.slow\ndef test_slow():\n    assert False\n")
    assert run(project)[0] == 0
    edit(project, "return 1", "return 3")
    rc, out = run(project)
    assert rc == 0 and "all 3 tests ran" in out


@needs_testmon
def test_a_fast_suite_is_left_alone(project):
    (project / "ctx.toml").write_text("version = 1\n[tests]\nquick = true\n")
    run(project)
    edit(project, "return 2", "return 9")
    rc, out = run(project)
    assert rc != 0 and SHOWN not in out


@needs_testmon
@pytest.mark.parametrize("args", [["tests/test_a.py::test_a"], ["-k", "test_a"], ["-ktest_a"], ["--collect-only"]])
def test_tests_asked_for_by_name_run_as_asked(project, args):
    run(project)
    assert SHOWN not in run(project, *args)[1]


@needs_testmon
def test_options_from_the_environment_or_the_configuration_count(project):
    run(project)
    assert SHOWN not in run(project, extra={"PYTEST_ADDOPTS": "-k test_a"})[1]
    (project / "pytest.ini").write_text("[pytest]\npythonpath = .\naddopts = -k test_a\n")
    assert SHOWN not in run(project)[1]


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

    assert quick_tests_line(["1 passed in 0.1s", SAID + "all 9 tests ran"]) == ["  quick tests: all 9 tests ran"]
    assert quick_tests_line(["1 passed in 0.1s"]) == []
    assert json.dumps(quick_tests_line([]))
