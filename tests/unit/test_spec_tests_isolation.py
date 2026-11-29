"""Per-file isolation of the framework-edit blind spec-tests gate.

`recipes/framework-edit/verifiers/spec-tests.py` used to run pytest ONCE over
the whole spec directory. Pytest imports every spec file before running any
test, so one file's import-time ``sys.modules`` / ``sys.path`` surgery changes
the modules a sibling file bound at its own import — a correct change then fails
for a reason that has nothing to do with it.

These tests pin the fix: two or more spec files each run in their own pytest
process and the outputs merge into the text shape the existing parsers read;
``MO_SPEC_TESTS_JOINT=1`` restores the joint process; a single file keeps the
pre-isolation argv byte-for-byte; and `import_time_surgery` reports the surgery
statically without failing the gate.

The verifier is a standalone script, loaded with
``importlib.util.spec_from_file_location`` exactly as
``test_spec_tests_harness_defects.py`` does.
"""
from __future__ import annotations

import importlib.util
import io
import re
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
VERIFIER = REPO / "recipes" / "framework-edit" / "verifiers" / "spec-tests.py"


@pytest.fixture(scope="module")
def verifier():
    spec = importlib.util.spec_from_file_location("spec_tests_isolation", VERIFIER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


PASS = "def test_passes():\n    assert True\n"
FAIL = "def test_fails():\n    raise ValueError(\"boom\")\n"

# A package whose app resolves `deps` through `pkg` on every call, plus two spec
# files that interfere when imported into one process.
_PKG_DEPS = 'VALUE = "original"\n'
_PKG_APP = "def get():\n    from pkg import deps\n    return deps.VALUE\n"
_INTERFERENCE_A = (
    "from pkg import app\n"
    "from pkg import deps\n"
    "\n"
    "\n"
    "def test_patched_deps_reach_app():\n"
    '    deps.VALUE = "patched"\n'
    '    assert app.get() == "patched"\n'
)
_INTERFERENCE_B = (
    "import sys\n"
    "\n"
    "for _name in list(sys.modules):\n"
    '    if _name == "pkg" or _name.startswith("pkg."):\n'
    "        del sys.modules[_name]\n"
    "\n"
    "import pkg.app  # noqa: F401\n"
    "\n"
    "\n"
    "def test_b_is_alive():\n"
    "    assert True\n"
)


def _interference_dir(tmp_path: Path) -> Path:
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(tmp_path / "pkg" / "deps.py", _PKG_DEPS)
    _write(tmp_path / "pkg" / "app.py", _PKG_APP)
    spec_dir = tmp_path / "spec-tests"
    _write(spec_dir / "test_a.py", _INTERFERENCE_A)
    _write(spec_dir / "test_b.py", _INTERFERENCE_B)
    return spec_dir


# ── Done When 1: isolation removes cross-file interference ───────────────────

def test_isolated_mode_removes_cross_file_interference(verifier, tmp_path, monkeypatch):
    """Kickoff: 'With the default (isolated) mode, `run_spec_tests` returns rc 0,
    and the merged text's item lines show every test PASSED.'"""
    spec_dir = _interference_dir(tmp_path)
    monkeypatch.delenv("MO_SPEC_TESTS_JOINT", raising=False)
    monkeypatch.setenv("MO_TARGET_CWD", str(tmp_path))

    rc, timed_out, text = verifier.run_spec_tests(str(spec_dir), [], 120, io.StringIO())

    assert timed_out is False
    assert rc == 0, text
    outcomes = {nodeid: outcome for outcome, nodeid in verifier.summary_entries(text)}
    assert outcomes["test_a.py::test_patched_deps_reach_app"] == "PASSED", text
    assert outcomes["test_b.py::test_b_is_alive"] == "PASSED", text
    assert all(outcome == "PASSED" for outcome, _ in verifier.summary_entries(text))
    assert "===== spec file test_a.py =====" in text
    assert "===== spec file test_b.py =====" in text


def test_joint_opt_out_restores_one_process_and_the_interference(
        verifier, tmp_path, monkeypatch):
    """Kickoff: 'The env var `MO_SPEC_TESTS_JOINT=1` restores the single joint
    process.'"""
    spec_dir = _interference_dir(tmp_path)
    monkeypatch.setenv("MO_SPEC_TESTS_JOINT", "1")
    monkeypatch.setenv("MO_TARGET_CWD", str(tmp_path))

    calls: list[list[str]] = []
    real_run = verifier._run_pytest

    def recording_run(argv, timeout):
        calls.append(list(argv))
        return real_run(argv, timeout)

    monkeypatch.setattr(verifier, "_run_pytest", recording_run)

    rc, timed_out, text = verifier.run_spec_tests(str(spec_dir), [], 120, io.StringIO())

    assert timed_out is False
    assert len(calls) == 1, calls
    assert calls[0][4] == str(spec_dir)
    assert rc != 0, text
    outcomes = {nodeid: outcome for outcome, nodeid in verifier.summary_entries(text)}
    assert outcomes["test_a.py::test_patched_deps_reach_app"] == "FAILED", text
    assert "===== spec file " not in text


def test_joint_knob_is_documented_in_the_module_docstring(verifier):
    """Kickoff: 'Document it in the module docstring.'"""
    assert "MO_SPEC_TESTS_JOINT" in (verifier.__doc__ or "")


# ── Done When 2: merged text parses like a joint run ────────────────────────

def test_merged_text_parses_like_a_joint_run(verifier, tmp_path, monkeypatch):
    """Kickoff: 'The parsers `failure_exceptions`, `harness_defects` and
    `evaluate` must produce the same results on merged text as on a joint run
    whose tests all behave the same.'"""
    spec_dir = tmp_path / "spec-tests"
    _write(spec_dir / "test_one.py", PASS)
    _write(spec_dir / "test_two.py", FAIL)
    _write(spec_dir / "test_three.py", PASS)
    monkeypatch.delenv("MO_SPEC_TESTS_JOINT", raising=False)
    monkeypatch.setenv("MO_TARGET_CWD", str(tmp_path))

    rc, timed_out, text = verifier.run_spec_tests(str(spec_dir), [], 120, io.StringIO())
    selected = ["test_one.py::test_passes", "test_two.py::test_fails",
                "test_three.py::test_passes"]

    assert timed_out is False
    assert rc != 0
    assert verifier.failed_items(text, selected) == ["test_two.py::test_fails"], text
    exceptions = verifier.failure_exceptions(text)
    assert "ValueError" in exceptions["test_fails"]
    assert "boom" in exceptions["test_fails"]
    assert verifier.harness_defects(text) == {}

    distinct = {nodeid: outcome for outcome, nodeid in verifier.summary_entries(text)}
    assert sorted(n for n, o in distinct.items() if o == "PASSED") == [
        "test_one.py::test_passes", "test_three.py::test_passes"]
    assert sorted(n for n, o in distinct.items() if o == "FAILED") == [
        "test_two.py::test_fails"]

    totals = [line.strip() for line in text.splitlines()
              if verifier._SUMMARY_TOTAL_RE.match(line.strip())]
    assert "1 failed" in totals[-1] and "2 passed" in totals[-1], totals[-1]
    for name in ("test_one.py", "test_two.py", "test_three.py"):
        assert f"===== spec file {name} =====" in text


# ── Done When 3: a deselect reaches only the file it names ──────────────────

_TWO_TESTS = (
    "def test_keep():\n    assert True\n\n\n"
    "def test_skipme():\n    assert True\n"
)


def test_deselect_is_scoped_to_the_named_file(verifier, tmp_path, monkeypatch):
    """Kickoff: 'Pass each `--deselect` only to the process whose file it names.'"""
    spec_dir = tmp_path / "spec-tests"
    _write(spec_dir / "test_one.py", _TWO_TESTS)
    _write(spec_dir / "test_two.py",
           "def test_other():\n    assert True\n\n\n"
           "def test_another():\n    assert True\n")
    monkeypatch.delenv("MO_SPEC_TESTS_JOINT", raising=False)
    monkeypatch.setenv("MO_TARGET_CWD", str(tmp_path))

    calls: list[list[str]] = []
    real_run = verifier._run_pytest

    def recording_run(argv, timeout):
        calls.append(list(argv))
        return real_run(argv, timeout)

    monkeypatch.setattr(verifier, "_run_pytest", recording_run)

    rc, timed_out, text = verifier.run_spec_tests(
        str(spec_dir), ["test_one.py::test_skipme"], 120, io.StringIO())

    assert timed_out is False
    assert rc == 0, text
    assert len(calls) == 2, calls
    one = next(argv for argv in calls
               if any(Path(arg).name == "test_one.py" for arg in argv))
    two = next(argv for argv in calls
               if any(Path(arg).name == "test_two.py" for arg in argv))
    deselects = [one[i + 1] for i, arg in enumerate(one[:-1]) if arg == "--deselect"]
    assert deselects == ["test_one.py::test_skipme"], one
    assert "--deselect" not in two, two
    assert set(verifier.executed_items(text)) == {
        "test_one.py::test_keep", "test_two.py::test_other",
        "test_two.py::test_another"}


# ── Done When 4: one shared timeout budget ──────────────────────────────────

def test_shared_timeout_budget_stops_later_files(verifier, tmp_path, monkeypatch):
    """Kickoff: 'When the budget runs out before a file starts, the result is
    `timed_out=True` and the file is reported as not run.'

    The clock is faked, not slept: the fake `_run_pytest` advances it past the
    whole budget, so the second file starts with none left."""
    spec_dir = tmp_path / "spec-tests"
    _write(spec_dir / "test_one.py", PASS)
    _write(spec_dir / "test_two.py", PASS)
    monkeypatch.delenv("MO_SPEC_TESTS_JOINT", raising=False)
    monkeypatch.setenv("MO_TARGET_CWD", str(tmp_path))

    clock = {"now": 100.0}

    class _FakeTime:
        @staticmethod
        def monotonic():
            return clock["now"]

    monkeypatch.setattr(verifier, "time", _FakeTime())

    calls: list[list[str]] = []

    def fake_run(argv, timeout):
        calls.append(list(argv))
        clock["now"] += timeout + 0.5  # consume the whole 1 s budget
        return 0, False, "1 passed in 1.05s\n"

    monkeypatch.setattr(verifier, "_run_pytest", fake_run)

    rc, timed_out, text = verifier.run_spec_tests(str(spec_dir), [], 1, io.StringIO())

    assert timed_out is True, (rc, text)
    assert len(calls) == 1, calls
    assert any(Path(arg).name == "test_one.py" for arg in calls[0])
    assert "not run (shared timeout budget exhausted)" in text


# ── Done When 5: one file keeps the joint, directory argv ───────────────────

def test_single_file_uses_the_directory_argv(verifier, tmp_path, monkeypatch):
    """Kickoff: 'With exactly one spec file, behaviour is byte-identical to
    today: a single process over the directory.'"""
    spec_dir = tmp_path / "spec-tests"
    _write(spec_dir / "test_only.py", PASS)
    monkeypatch.delenv("MO_SPEC_TESTS_JOINT", raising=False)
    monkeypatch.setenv("MO_TARGET_CWD", str(tmp_path))

    calls: list[list[str]] = []

    def fake_run(argv, timeout):
        calls.append(list(argv))
        return 0, False, "1 passed in 0.01s\n"

    monkeypatch.setattr(verifier, "_run_pytest", fake_run)

    rc, timed_out, text = verifier.run_spec_tests(str(spec_dir), [], 60, io.StringIO())

    assert rc == 0
    assert timed_out is False
    assert len(calls) == 1, calls
    assert calls[0] == verifier._pytest_argv(
        str(spec_dir), "-rA", "--continue-on-collection-errors")
    assert calls[0][4] == str(spec_dir)
    assert str(spec_dir / "test_only.py") not in calls[0]
    assert "===== spec file " not in text


def test_no_tests_collected_on_one_file_is_still_success(verifier, tmp_path, monkeypatch):
    """pytest rc=5 ("no tests collected") after a full deselect must not fail the
    gate."""
    spec_dir = tmp_path / "spec-tests"
    _write(spec_dir / "test_one.py", PASS)
    _write(spec_dir / "test_two.py", PASS)
    monkeypatch.delenv("MO_SPEC_TESTS_JOINT", raising=False)
    monkeypatch.setenv("MO_TARGET_CWD", str(tmp_path))
    monkeypatch.setattr(verifier, "_run_pytest", lambda argv, timeout: (5, False, ""))

    rc, timed_out, _ = verifier.run_spec_tests(str(spec_dir), [], 60, io.StringIO())

    assert rc == 0
    assert timed_out is False


def test_none_rc_does_not_hide_a_later_real_refutation(verifier, tmp_path, monkeypatch):
    """A file whose pytest could not start (rc=None) judges nothing. The first
    NON-ZERO INTEGER rc still wins, so a later refutation is not masked as a
    toolchain abstention."""
    spec_dir = tmp_path / "spec-tests"
    _write(spec_dir / "test_one.py", PASS)
    _write(spec_dir / "test_two.py", FAIL)
    monkeypatch.delenv("MO_SPEC_TESTS_JOINT", raising=False)
    monkeypatch.setenv("MO_TARGET_CWD", str(tmp_path))

    def fake_run(argv, timeout):
        if Path(argv[4]).name == "test_one.py":
            return None, False, ""  # pytest could not be started
        return 1, False, "FAILED test_two.py::test_fails\n1 failed in 0.01s\n"

    monkeypatch.setattr(verifier, "_run_pytest", fake_run)

    rc, timed_out, _ = verifier.run_spec_tests(str(spec_dir), [], 60, io.StringIO())

    assert rc == 1
    assert timed_out is False


def test_merged_total_reports_skipped_like_pytest(verifier):
    """The synthesized total line must count SKIPPED, which `-rA` prints in its
    `SKIPPED [n]` form rather than as a nodeid item line."""
    block = (
        "PASSED test_a.py::test_one\n"
        "PASSED test_a.py::test_two\n"
        "SKIPPED [1] test_a.py:9: not on this platform\n"
        "2 passed, 1 skipped in 0.02s\n"
    )
    merged = verifier._merge_spec_outputs([("test_a.py", block)], 0.5)
    totals = [line.strip() for line in merged.splitlines()
              if verifier._SUMMARY_TOTAL_RE.match(line.strip())]
    assert totals[-1] == "2 passed, 1 skipped in 0.50s", totals


# ── Done When 6: the static import-time surgery check ───────────────────────

_SURGERY_FILES = {
    "test_del_modules.py": 'import sys\n\ndel sys.modules["os"]\n',
    "test_assign_modules.py": 'import sys\n\nsys.modules["os"] = None\n',
    "test_modules_pop.py": 'import sys\n\nsys.modules.pop("os", None)\n',
    "test_modules_clear.py": "import sys\n\nsys.modules.clear()\n",
    "test_modules_update.py": "import sys\n\nsys.modules.update({})\n",
    "test_path_insert.py": 'import sys\n\nsys.path.insert(0, "/tmp/x")\n',
    "test_path_append.py": 'import sys\n\nsys.path.append("/tmp/x")\n',
    "test_path_remove.py": 'import sys\n\nsys.path.remove("/tmp/x")\n',
    "test_reload.py": "import importlib\nimport sys\n\nimportlib.reload(sys)\n",
}


def test_import_time_surgery_flags_module_level_statements(verifier, tmp_path):
    """Kickoff: 'Returns `{file: [line descriptions]}` for module-level (not
    inside a `def`) statements' that mutate `sys.modules`, call
    `sys.path.insert`/`append`/`remove`, or call `importlib.reload`."""
    spec_dir = tmp_path / "spec-tests"
    for name, body in _SURGERY_FILES.items():
        _write(spec_dir / name, body)
    _write(spec_dir / "test_clean.py", PASS)

    hits = verifier.import_time_surgery(str(spec_dir))
    by_name = {Path(key).name: value for key, value in hits.items()}

    for name in _SURGERY_FILES:
        assert by_name.get(name), f"{name} was not flagged: {hits}"
        assert all(isinstance(item, str) and item.strip() for item in by_name[name])
    assert not by_name.get("test_clean.py")


def test_import_time_surgery_ignores_function_scope(verifier, tmp_path):
    """Kickoff: 'Statements inside a function or fixture are allowed.'"""
    spec_dir = tmp_path / "spec-tests"
    _write(spec_dir / "test_inside.py", (
        "import importlib\n"
        "import sys\n"
        "\n"
        "import pytest\n"
        "\n"
        "\n"
        "def _deferred_surgery():\n"
        '    del sys.modules["os"]\n'
        '    sys.path.insert(0, "/tmp/x")\n'
        "    return importlib.reload(sys)\n"
        "\n"
        "\n"
        "@pytest.fixture\n"
        "def fresh_module():\n"
        '    sys.path.append("/tmp/x")\n'
        "    return importlib.reload(sys)\n"
    ))

    hits = verifier.import_time_surgery(str(spec_dir))
    assert not {Path(key).name: value for key, value in hits.items()}.get("test_inside.py")


# ── Done When 7: the defect report gains, never overwrites, the section ─────

_RUN_FAIL_TEXT = (
    "===== spec file test_surgery.py =====\n"
    "============================= test session starts ==============================\n"
    "collected 1 item\n"
    "\n"
    "=================================== FAILURES ===================================\n"
    "______________________________ test_needs_change ______________________________\n"
    "\n"
    "    def test_needs_change():\n"
    ">       assert 1 == 2\n"
    "E       assert 1 == 2\n"
    "\n"
    "test_surgery.py:8: AssertionError\n"
    "=========================== short test summary info ============================\n"
    "FAILED test_surgery.py::test_needs_change - assert 1 == 2\n"
    "========================= 1 failed in 0.01s ===========================\n"
)

_SURGERY_SUITE = (
    '"""Spec file that performs import-time path surgery."""\n'
    "import sys\n"
    "\n"
    'sys.path.insert(0, "/nonexistent/not-imported")\n'
    "\n"
    "\n"
    "def test_needs_change():\n"
    '    """Kickoff: \'the gate reports a failing file with an import-time hit\'."""\n'
    "    assert 1 == 2\n"
)

# A pytest USAGE error inside the test code — a harness defect, so every
# failure is one and the defect report RB-18 reads is created.
_RUN_HARNESS_FAIL_TEXT = (
    "===== spec file test_surgery.py =====\n"
    "============================= test session starts ==============================\n"
    "collected 1 item\n"
    "\n"
    "=================================== FAILURES ===================================\n"
    "______________________________ test_needs_change ______________________________\n"
    "\n"
    "spec-tests/test_surgery.py:8: in <module>\n"
    'Fixture "driver" called directly. Fixtures are not meant to be called directly,\n'
    "but are created automatically when test functions request them as parameters.\n"
    "=========================== short test summary info ============================\n"
    "FAILED test_surgery.py::test_needs_change - Failed: Fixture called directly\n"
)


def _run_dir_with_surgery(tmp_path: Path, name: str) -> Path:
    run_dir = tmp_path / name
    _write(run_dir / "spec-tests" / "test_surgery.py", _SURGERY_SUITE)
    return run_dir


def _stub_evaluate(verifier, monkeypatch, text: str = _RUN_FAIL_TEXT):
    monkeypatch.setattr(verifier, "author_node_end",
                        lambda run_dir: (time.time() + 3600, ""))
    monkeypatch.setattr(verifier, "collect_nodeids",
                        lambda spec_dir_path, timeout: (
                            ["test_surgery.py::test_needs_change"], False))
    monkeypatch.setattr(verifier, "run_spec_tests",
                        lambda *args, **kwargs: (1, False, text))


def test_defect_report_gains_the_surgery_section(verifier, tmp_path, monkeypatch):
    """Kickoff: 'When the gate fails and any failing file has a hit, append a
    section `## Import-time module surgery` to `<run_dir>/spec-test-defect.md`
    listing the hits.'

    The failure here is a harness defect, so the defect report is legitimately
    created and the surgery section rides along in it."""
    _stub_evaluate(verifier, monkeypatch, _RUN_HARNESS_FAIL_TEXT)
    run_dir = _run_dir_with_surgery(tmp_path, "run")
    log_path = tmp_path / "evaluate.log"
    with open(log_path, "w", encoding="utf-8") as log:
        result = verifier.evaluate(str(run_dir), log)

    assert result["pass"] is False
    report = run_dir / verifier.SPEC_DEFECT_REPORT_NAME
    assert report.is_file()
    content = report.read_text(encoding="utf-8")
    assert "## Import-time module surgery" in content
    assert "test_surgery.py" in content
    # Every hit is logged as `[spec-isolation] <file>:<line> <description>`.
    log_text = log_path.read_text(encoding="utf-8")
    assert "[spec-isolation]" in log_text
    assert re.search(
        r"^\[spec-isolation\] test_surgery\.py:4 calls sys\.path\.insert\(\)$",
        log_text, re.MULTILINE), log_text


def test_real_refutation_with_a_surgery_hit_files_only_the_advisory(
        verifier, tmp_path, monkeypatch):
    """A real refutation in a file with a surgery hit must NOT file
    spec-test-defect.md: RB-18 (mini_ork/cli/execute.py) ends the revise rounds
    when that file exists, and this failure is one the implementer can still
    fix. The hits go to the advisory `spec-test-isolation.md` instead, which
    RB-18 does not read, and still reach the result JSON. (Review of run
    spec-isolation-20261129, finding F1.)"""
    _stub_evaluate(verifier, monkeypatch, _RUN_FAIL_TEXT)
    run_dir = _run_dir_with_surgery(tmp_path, "run-refutation")
    with open(tmp_path / "evaluate.log", "w", encoding="utf-8") as log:
        result = verifier.evaluate(str(run_dir), log)

    assert result["pass"] is False
    assert result["harness_defects"] == []
    assert result["import_time_surgery"]["test_surgery.py"]
    assert not (run_dir / verifier.SPEC_DEFECT_REPORT_NAME).exists()
    advisory = run_dir / verifier.SPEC_ISOLATION_REPORT_NAME
    assert advisory.is_file()
    content = advisory.read_text(encoding="utf-8")
    assert "## Import-time module surgery" in content
    assert "test_surgery.py" in content
    assert "harness defect:" not in content


def test_real_refutation_without_a_surgery_hit_files_no_defect_report(
        verifier, tmp_path, monkeypatch):
    """A plain refutation with no hit leaves the report alone: the surgery rule
    widens when the section is filed, not when any failure is."""
    _stub_evaluate(verifier, monkeypatch, _RUN_FAIL_TEXT)
    run_dir = tmp_path / "run-plain"
    _write(run_dir / "spec-tests" / "test_surgery.py", (
        "def test_needs_change():\n"
        "    \"\"\"Kickoff: 'a plain refutation'.\"\"\"\n"
        "    assert 1 == 2\n"
    ))
    result = verifier.evaluate(str(run_dir), io.StringIO())

    assert result["pass"] is False
    assert result["harness_defects"] == []
    assert "import_time_surgery" not in result
    assert not (run_dir / verifier.SPEC_DEFECT_REPORT_NAME).exists()


def test_implementer_filed_defect_report_is_never_overwritten(verifier, tmp_path, monkeypatch):
    """Kickoff: 'An implementer-filed report is never overwritten.'"""
    _stub_evaluate(verifier, monkeypatch, _RUN_HARNESS_FAIL_TEXT)
    run_dir = _run_dir_with_surgery(tmp_path, "run-existing")
    sentinel = b"# Spec-test defect (filed by the implementer)\n\n- do not touch\n"
    report = run_dir / verifier.SPEC_DEFECT_REPORT_NAME
    report.write_bytes(sentinel)

    verifier.evaluate(str(run_dir), io.StringIO())

    assert report.read_bytes() == sentinel


# ── Done When 9: the authoring prompt forbids the surgery ───────────────────

def test_author_prompt_forbids_import_time_module_surgery():
    """Kickoff: 'spec files must not mutate `sys.modules` or `sys.path` and must
    not reload modules at import time.'"""
    text = (REPO / "recipes" / "framework-edit" / "prompts"
            / "spec-test-author.md").read_text(encoding="utf-8")
    assert "sys.modules" in text
    assert "sys.path" in text
    assert "importlib.import_module" in text
    assert "importlib.reload" in text
