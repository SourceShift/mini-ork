"""Harness-defect detection in `recipes/framework-edit/verifiers/spec-tests.py`.

A blind spec test can be unsatisfiable: calling a decorated fixture as a plain
function, requesting a fixture that does not exist, or asking for one from the
wrong scope are pytest USAGE errors inside the test code. No implementation can
make them pass, so the verifier labels them and — when every failure is one —
files `<run_dir>/spec-test-defect.md` so RB-18 stops the revise rounds instead
of spending them on an impossible clause.

Hermetic: a temp run dir with a temp state.db carrying a future-dated
`spec_test_author` node_end (so the tamper fence never fires), and the verifier
loaded with `importlib.util.spec_from_file_location` so `harness_defects` can be
exercised directly.
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sqlite3
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
VERIFIER = REPO / "recipes" / "framework-edit" / "verifiers" / "spec-tests.py"

RUN_ID = "spec-harness-defects"
AUTHOR_NODE = "spec_test_author"
SPEC_FILE = "test_spec_subject.py"
REPORT = "spec-test-defect.md"

FIXTURE_TEST = "test_calls_fixture_directly"
PLAIN_TEST = "test_fails_plainly"


@pytest.fixture(scope="module")
def verifier():
    spec = importlib.util.spec_from_file_location("spec_tests_verifier_harness", VERIFIER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Every suite below quotes the kickoff in each test's docstring, which is what
# the verifier reads as the failed clause.
SUITE_FIXTURE_DEFECT = (
    "import pytest\n"
    "\n"
    "\n"
    "@pytest.fixture\n"
    "def driver(tmp_path):\n"
    "    return tmp_path\n"
    "\n"
    "\n"
    "def test_calls_fixture_directly():\n"
    '    """Kickoff: a fixture is not a plain function."""\n'
    "    driver(1)\n"
    "\n"
    "\n"
    "def test_passes():\n"
    '    """Kickoff: the rest of the suite still runs."""\n'
    "    assert True\n"
)

SUITE_MIXED = (
    "import pytest\n"
    "\n"
    "\n"
    "@pytest.fixture\n"
    "def driver(tmp_path):\n"
    "    return tmp_path\n"
    "\n"
    "\n"
    "def test_calls_fixture_directly():\n"
    '    """Kickoff: a fixture is not a plain function."""\n'
    "    driver(1)\n"
    "\n"
    "\n"
    "def test_fails_plainly():\n"
    '    """Kickoff: a real refutation still gates the run."""\n'
    "    assert False\n"
    "\n"
    "\n"
    "def test_passes():\n"
    '    """Kickoff: the rest of the suite still runs."""\n'
    "    assert True\n"
)

SUITE_ALL_PASSING = (
    "def test_passes():\n"
    '    """Kickoff: a suite that holds passes."""\n'
    "    assert True\n"
)


# ── harness_defects on captured pytest output ───────────────────────────────

def test_fixture_called_directly_records_the_bare_line(verifier):
    """Kickoff: 'the `Fixture "driver" called directly` line sits under
    `___ test_a ___` with no `E` line'."""
    output = "\n".join([
        "=================================== FAILURES ===================================",
        "___________________________ test_a ____________________________",
        "",
        "spec-tests/test_spec_x.py:11: in <module>",
        'Fixture "driver" called directly. Fixtures are not meant to be called directly,',
        "but are created automatically when test functions request them as parameters.",
        "=========================== short test summary info ============================",
        "FAILED test_spec_x.py::test_a - Failed: Fixture called directly",
    ])
    found = verifier.harness_defects(output)
    assert found == {
        "test_a": 'Fixture "driver" called directly. Fixtures are not meant to be called directly,'}


def test_error_at_setup_of_unknown_fixture_is_keyed_to_the_unit(verifier):
    """Kickoff: 'An `ERROR at setup of test_b` block containing
    `fixture 'nope' not found` → `{"test_b": ...}`.'"""
    output = "\n".join([
        "==================================== ERRORS ====================================",
        "_____________________ ERROR at setup of test_b _______________________",
        "",
        "file /nowhere/spec-tests/test_spec_x.py, line 8",
        "  def test_b(nope):",
        "E   fixture 'nope' not found",
        ">       available fixtures: capfd, tmp_path",
    ])
    found = verifier.harness_defects(output)
    assert found == {"test_b": "E   fixture 'nope' not found"}


def test_ordinary_assertion_error_is_not_a_harness_defect(verifier):
    """Kickoff: 'An ordinary `E   AssertionError: assert 1 == 2` block → not recorded.'"""
    output = "\n".join([
        "=================================== FAILURES ===================================",
        "___________________________ test_plain ____________________________",
        "",
        "    assert 1 == 2",
        "E   AssertionError: assert 1 == 2",
        "=========================== short test summary info ============================",
        "FAILED test_spec_x.py::test_plain - AssertionError: assert 1 == 2",
    ])
    assert verifier.harness_defects(output) == {}


def test_short_summary_section_is_never_attributed_to_a_block(verifier):
    """Kickoff: '===== section lines (e.g. `short test summary info`) end the
    current block.'"""
    output = "\n".join([
        "___________________________ test_block ____________________________",
        "",
        'Fixture "driver" called directly. Fixtures are not meant to be called directly,',
        "=========================== short test summary info ============================",
        'FAILED test_spec_x.py::test_sum - Failed: Fixture "driver" called directly.',
        "E   fixture 'ghost' not found",
    ])
    found = verifier.harness_defects(output)
    assert set(found) == {"test_block"}, found


# ── evaluate end to end ─────────────────────────────────────────────────────

def _make_run_dir(tmp_path: Path, monkeypatch, suite: str) -> Path:
    run_dir = tmp_path / "run"
    spec_dir = run_dir / "spec-tests"
    spec_dir.mkdir(parents=True)
    (spec_dir / SPEC_FILE).write_text(suite, encoding="utf-8")
    (run_dir / f"context-{AUTHOR_NODE}.json").write_text(
        f"Spec tests written: {SPEC_FILE}\n", encoding="utf-8")
    db = tmp_path / "state.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE run_events ("
                "run_id TEXT, event_type TEXT, created_at INTEGER, payload_json TEXT)")
    # Far future: no spec file can be "modified after authoring".
    con.execute("INSERT INTO run_events VALUES (?, ?, ?, ?)",
                (RUN_ID, "node_end", 4_000_000_000,
                 '{"node_id": "spec_test_author"}'))
    con.commit()
    con.close()
    monkeypatch.setenv("MINI_ORK_RUN_ID", RUN_ID)
    monkeypatch.setenv("MINI_ORK_DB", str(db))
    monkeypatch.setenv("MO_SPEC_TESTS_TIMEOUT_S", "300")
    return run_dir


def _evaluate(verifier, run_dir: Path, tmp_path: Path) -> dict:
    log_path = tmp_path / "evaluate.log"
    with open(log_path, "w", encoding="utf-8") as fh:
        return verifier.evaluate(str(run_dir), fh)


def _pass_check(result: dict) -> dict:
    for check in result["checks"]:
        if check.get("name") == "spec-tests-pass":
            return check
    raise AssertionError("no spec-tests-pass check in " + repr(result["checks"]))


def test_every_failure_marked_files_the_defect_report(verifier, tmp_path, monkeypatch):
    """Kickoff: 'When every failure is marked (at least one failure exists) …
    write it.' A run never passes on broken tests."""
    run_dir = _make_run_dir(tmp_path, monkeypatch, SUITE_FIXTURE_DEFECT)
    result = _evaluate(verifier, run_dir, tmp_path)

    assert result["pass"] is False
    assert result["rc"] != 0
    assert result["harness_defects"] == [f"{SPEC_FILE}::{FIXTURE_TEST}"]

    report = run_dir / REPORT
    assert report.is_file()
    assert result["harness_defect_report"] == str(report)
    text = report.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "# Spec-test defect (detected by the spec-tests verifier)"
    assert f"`{SPEC_FILE}::{FIXTURE_TEST}`" in text
    assert 'Fixture "driver" called directly' in text

    check = _pass_check(result)
    assert not check["pass"] and check["gating"]
    assert "harness defect:" in check["actual"]


def test_mixed_failures_are_labelled_but_no_report_is_filed(verifier, tmp_path, monkeypatch):
    """Kickoff: 'Mixed failures are labelled, so the implementer knows which
    ones not to chase.' The report is filed only when EVERY failure is one."""
    run_dir = _make_run_dir(tmp_path, monkeypatch, SUITE_MIXED)
    result = _evaluate(verifier, run_dir, tmp_path)

    assert not (run_dir / REPORT).exists()
    assert result["harness_defects"] == [f"{SPEC_FILE}::{FIXTURE_TEST}"]

    by_test = {failure["test"]: failure for failure in result["failures"]}
    assert "harness_defect" in by_test[f"{SPEC_FILE}::{FIXTURE_TEST}"]
    assert "harness_defect" not in by_test[f"{SPEC_FILE}::{PLAIN_TEST}"]

    actual = _pass_check(result)["actual"]
    assert "harness defect:" in actual
    assert "AssertionError: assert False" in actual


def test_implementer_filed_report_is_left_byte_for_byte(verifier, tmp_path, monkeypatch):
    """Kickoff: 'if `<run_dir>/spec-test-defect.md` does not exist (never
    overwrite an implementer-filed one)'."""
    sentinel = b"# Spec-test defect (filed by the implementer)\n\nDo not overwrite me.\n"
    run_dir = _make_run_dir(tmp_path, monkeypatch, SUITE_FIXTURE_DEFECT)
    (run_dir / REPORT).write_bytes(sentinel)
    result = _evaluate(verifier, run_dir, tmp_path)

    assert (run_dir / REPORT).read_bytes() == sentinel
    assert result["harness_defects"] == [f"{SPEC_FILE}::{FIXTURE_TEST}"]


def test_all_passing_suite_has_no_harness_defects_and_no_report(verifier, tmp_path, monkeypatch):
    """Kickoff: '`result["harness_defects"]` is the sorted list of marked test
    ids, always present (`[]` when none).'"""
    run_dir = _make_run_dir(tmp_path, monkeypatch, SUITE_ALL_PASSING)
    result = _evaluate(verifier, run_dir, tmp_path)

    assert result["pass"] is True
    assert result["rc"] == 0
    assert result["harness_defects"] == []
    assert not (run_dir / REPORT).exists()


# ── self_inflicted_faults ───────────────────────────────────────────────────
# A spec test that breaks in its OWN code (helper arity, a crash in a non-test
# helper, a NameError) never reaches the code under test. `harness_defects`
# only knows pytest usage errors, so these are classified separately.

_FIXTURE_SPEC = '''\
from pathlib import Path


def _strengthen(monkeypatch, trees, *, base):
    return base


def build_run_dir(tmp):
    (Path(tmp) / "run" / "sub").mkdir()
    return tmp


def helper_probe(value):
    return value
'''


def _spec_on_disk(tmp_path: Path) -> tuple[Path, Path]:
    spec_dir = tmp_path / "spec-tests"
    spec_dir.mkdir()
    spec_file = spec_dir / "test_spec_fixture.py"
    spec_file.write_text(_FIXTURE_SPEC, encoding="utf-8")
    return spec_dir, spec_file


def _trace_block(unit: str, frames, e_line: str, footer: str) -> str:
    lines = ["_" * 30 + f" {unit} " + "_" * 30]
    for path, lineno, func in frames:
        lines.append(f"{path}:{lineno}: in {func}")
    lines.append("E   " + e_line)
    lines.append(footer)
    return "\n".join(lines)


def _trace(*blocks: str) -> str:
    return "=" * 25 + " FAILURES " + "=" * 25 + "\n" + "\n".join(blocks) + "\n"


def _stdlib_file() -> str:
    return str(Path(pathlib.__file__).resolve())


def _repo_file() -> Path:
    package = REPO / "mini_ork"
    for name in ("context.py", "__init__.py"):
        if (package / name).is_file():
            return (package / name).resolve()
    return next(package.glob("*.py")).resolve()


def test_arity_helper_defined_in_spec_file_is_self_inflicted(verifier, tmp_path):
    """Kickoff: 'the K3 arity case (helper defined in the spec file →
    self-inflicted)'."""
    spec_dir, spec_file = _spec_on_disk(tmp_path)
    output = _trace(_trace_block(
        "test_k3_arity",
        [(str(spec_file), 12, "test_k3_arity")],
        "TypeError: _strengthen() missing 1 required positional argument: 'monkeypatch'",
        f"{spec_file}:12: TypeError"))

    found = verifier.self_inflicted_faults(output, str(spec_dir))

    assert set(found) == {"test_k3_arity"}, found
    reason = found["test_k3_arity"]
    assert reason.startswith("self-inflicted TypeError in ")
    assert f"{spec_file}:12" in reason
    assert reason.endswith("the code under test was never reached")


def test_arity_naming_callable_not_in_spec_file_is_not_self_inflicted(verifier, tmp_path):
    """Kickoff: 'the same `TypeError` wording naming a function NOT defined in
    the spec file (e.g. the module under test's `recheck()`) → NOT
    self-inflicted'."""
    spec_dir, spec_file = _spec_on_disk(tmp_path)
    output = _trace(_trace_block(
        "test_foreign_callable",
        [(str(spec_file), 9, "test_foreign_callable")],
        "TypeError: recheck() missing 1 required positional argument: 'baseline'",
        f"{spec_file}:9: TypeError"))

    assert verifier.self_inflicted_faults(output, str(spec_dir)) == {}


def test_filenotfound_under_build_run_dir_is_self_inflicted(verifier, tmp_path):
    """Kickoff: 'the K12b `FileNotFoundError` raised under helper
    `build_run_dir` with only spec-file and stdlib frames → self-inflicted'."""
    spec_dir, spec_file = _spec_on_disk(tmp_path)
    stdlib = _stdlib_file()
    output = _trace(_trace_block(
        "test_k12b",
        [(str(spec_file), 20, "test_k12b"),
         (str(spec_file), 81, "build_run_dir"),
         (stdlib, 1032, "mkdir")],
        "FileNotFoundError: [Errno 2] No such file or directory: '/tmp/x/run/sub'",
        f"{stdlib}:1032: FileNotFoundError"))

    found = verifier.self_inflicted_faults(output, str(spec_dir))

    assert set(found) == {"test_k12b"}, found
    assert "build_run_dir" in found["test_k12b"]


def test_filenotfound_directly_in_test_body_is_not_self_inflicted(verifier, tmp_path):
    """Kickoff: 'a `FileNotFoundError` raised directly in a `test_*` function
    (the implementation did not write a file) → NOT self-inflicted'."""
    spec_dir, spec_file = _spec_on_disk(tmp_path)
    stdlib = _stdlib_file()
    output = _trace(_trace_block(
        "test_missing_artefact",
        [(str(spec_file), 7, "test_missing_artefact"),
         (stdlib, 415, "read_text")],
        "FileNotFoundError: [Errno 2] No such file or directory: 'state/run/artifact.json'",
        f"{stdlib}:415: FileNotFoundError"))

    assert verifier.self_inflicted_faults(output, str(spec_dir)) == {}


def test_repo_frame_outside_spec_dir_is_not_self_inflicted(verifier, tmp_path):
    """Kickoff: 'any frame inside the repo outside the spec dir → NOT
    self-inflicted'."""
    spec_dir, spec_file = _spec_on_disk(tmp_path)
    repo_file = _repo_file()
    output = _trace(_trace_block(
        "test_repo_frame",
        [(str(spec_file), 15, "test_repo_frame"),
         (str(spec_file), 30, "helper_probe"),
         (str(repo_file), 88, "load")],
        "ValueError: could not resolve the run root",
        f"{repo_file}:88: ValueError"))

    assert verifier.self_inflicted_faults(output, str(spec_dir)) == {}


def test_assertionerror_in_helper_is_not_self_inflicted(verifier, tmp_path):
    """Kickoff: '`AssertionError` in a helper → NOT self-inflicted'."""
    spec_dir, spec_file = _spec_on_disk(tmp_path)
    output = _trace(_trace_block(
        "test_asserts",
        [(str(spec_file), 40, "test_asserts"),
         (str(spec_file), 52, "helper_probe")],
        "assert 1 == 2",
        f"{spec_file}:52: AssertionError"))

    assert verifier.self_inflicted_faults(output, str(spec_dir)) == {}


def test_nameerror_in_a_test_is_self_inflicted(verifier, tmp_path):
    """Kickoff: '`NameError` in a test → self-inflicted'."""
    spec_dir, spec_file = _spec_on_disk(tmp_path)
    output = _trace(_trace_block(
        "test_nameerror",
        [(str(spec_file), 60, "test_nameerror")],
        "NameError: name 'expcted' is not defined",
        f"{spec_file}:60: NameError"))

    found = verifier.self_inflicted_faults(output, str(spec_dir))

    assert set(found) == {"test_nameerror"}, found
    assert "self-inflicted NameError in " in found["test_nameerror"]


def _bare_trace_block(unit: str, locations, e_line: str, footer: str) -> str:
    """A block shaped like real pytest's long output: no ``in <func>`` on the
    location lines (pytest prints the function name only on intermediate
    frames, never on the entry frame or the closing footer)."""
    lines = ["_" * 30 + f" {unit} " + "_" * 30]
    for path, lineno in locations:
        lines.append(f"{path}:{lineno}:")
    lines.append("E   " + e_line)
    lines.append(footer)
    return "\n".join(lines)


def test_helper_body_crash_without_in_frame_is_self_inflicted(verifier, tmp_path):
    """Kickoff: 'a crash inside a non-`test_*` helper' — real pytest prints the
    innermost location as `<path>:<line>: KeyError` with no `in <func>`, so the
    function has to be recovered from the source rather than guessed from the
    unit name (which starts with `test_` and would hide the fault)."""
    spec_dir, spec_file = _spec_on_disk(tmp_path)
    # `_FIXTURE_SPEC` line 9 is the body of `build_run_dir`.
    output = _trace(_bare_trace_block(
        "test_helper_key",
        [(str(spec_file), 9)],
        "KeyError: 'missing'",
        f"{spec_file}:9: KeyError"))

    found = verifier.self_inflicted_faults(output, str(spec_dir))

    assert set(found) == {"test_helper_key"}, found
    assert "(build_run_dir)" in found["test_helper_key"]


def test_module_level_nameerror_is_keyed_to_its_file(verifier, tmp_path):
    """Kickoff: 'a NameError/SyntaxError in the test' — a module-level NameError
    is a pytest collection error, whose header is `ERROR collecting <file>.py`.
    The prefix must be stripped so the reason can reach the module's tests."""
    spec_dir = tmp_path / "spec-tests"
    spec_dir.mkdir()
    spec_file = spec_dir / "test_spec_module.py"
    module = str(spec_file)
    output = "\n".join([
        "==================================== ERRORS ====================================",
        "____________________ ERROR collecting test_spec_module.py _____________________",
        f"{module}:3: in <module>",
        "    BROKEN = undefined_name",
        "E   NameError: name 'undefined_name' is not defined",
        "=========================== short test summary info ============================",
        "ERROR test_spec_module.py - NameError: name 'undefined_name' is not defined",
    ])

    found = verifier.self_inflicted_faults(output, str(spec_dir))

    assert set(found) == {"test_spec_module.py"}, found
    assert "self-inflicted NameError" in found["test_spec_module.py"]


# ── the payload: an all-harness suite abstains ─────────────────────────────

SUITE_SELF_INFLICTED = (
    "from pathlib import Path\n"
    "\n"
    "\n"
    "def _strengthen(monkeypatch, trees, *, base):\n"
    "    return base\n"
    "\n"
    "\n"
    "def build_run_dir(tmp):\n"
    '    (Path(tmp) / "run" / "sub").mkdir()\n'
    "    return tmp\n"
    "\n"
    "\n"
    "def test_arity():\n"
    '    """Kickoff: the helper is called with the wrong arity."""\n'
    '    _strengthen(["t"], base=2)\n'
    "\n"
    "\n"
    "def test_mkdir(tmp_path):\n"
    '    """Kickoff: the fixture helper mkdirs under a missing parent."""\n'
    "    build_run_dir(tmp_path)\n"
)

MIXED_EXTRA = (
    "\n\n"
    "def test_plain():\n"
    '    """Kickoff: a real refutation still gates the run."""\n'
    "    assert False\n"
)


def _payload(verifier, run_dir: Path) -> tuple[int, dict]:
    rc = verifier._normal(str(run_dir))
    return rc, json.loads(
        (run_dir / "verifier_spec-tests.json").read_text(encoding="utf-8"))


def test_all_self_inflicted_suite_payload_is_an_abstention(verifier, tmp_path, monkeypatch):
    """Kickoff: an all-harness suite yields verdict/status `unverified` and
    `failure_kind: harness`; the defect report is still filed."""
    run_dir = _make_run_dir(tmp_path, monkeypatch, SUITE_SELF_INFLICTED)

    rc, payload = _payload(verifier, run_dir)

    assert rc == 1
    assert payload["pass"] is False
    assert payload["verdict"] == "unverified", payload["verdict"]
    assert payload["status"] == "unverified", payload.get("status")
    assert payload["failure_kind"] == "harness", payload.get("failure_kind")
    assert sorted(payload["harness_defects"]) == ["test_arity", "test_mkdir"]
    assert payload["harness_defect_report"]
    assert (run_dir / REPORT).is_file()


def test_mixed_suite_payload_keeps_fail_verdict(verifier, tmp_path, monkeypatch):
    """Kickoff: 'a mixed suite keeps `verdict == "fail"`.'"""
    run_dir = _make_run_dir(tmp_path, monkeypatch, SUITE_SELF_INFLICTED + MIXED_EXTRA)

    rc, payload = _payload(verifier, run_dir)

    assert rc == 1
    assert payload["verdict"] == "fail", payload["verdict"]
    assert payload.get("status") != "unverified", payload.get("status")
    assert payload.get("failure_kind") != "harness", payload.get("failure_kind")
    assert not (run_dir / REPORT).exists()


# A genuine refutation and a self-inflicted fault can share a bare unit name
# across two spec files; the reason must never cross files.
SUITE_NAMEERROR = (
    "def test_payload():\n"
    '    """Kickoff: a NameError is the test\'s own fault."""\n'
    "    return missing_name + 1\n"
)

SUITE_ASSERTION = (
    "def test_payload():\n"
    '    """Kickoff: a real refutation still gates the run."""\n'
    "    assert False\n"
)


def test_same_unit_in_another_file_does_not_inherit_a_reason(verifier, tmp_path, monkeypatch):
    """Done-When 2: a real refutation in `test_spec_second.py::test_payload`
    must not abstain because `test_spec_subject.py::test_payload` is a NameError
    with the same bare unit name."""
    run_dir = _make_run_dir(tmp_path, monkeypatch, SUITE_NAMEERROR)
    (run_dir / "spec-tests" / "test_spec_second.py").write_text(
        SUITE_ASSERTION, encoding="utf-8")

    rc, payload = _payload(verifier, run_dir)

    assert rc == 1
    assert payload["verdict"] == "fail", payload["verdict"]
    assert payload.get("status") != "unverified", payload.get("status")
    by_test = {failure["test"]: failure for failure in payload["failures"]}
    assert "harness_defect" in by_test[f"{SPEC_FILE}::test_payload"]
    assert "harness_defect" not in by_test["test_spec_second.py::test_payload"]
    assert not (run_dir / REPORT).exists()


SUITE_MODULE_ERROR = (
    "BROKEN = undefined_name\n"
    "\n"
    "\n"
    "def test_x():\n"
    '    """Kickoff: a module-level NameError breaks the import."""\n'
    "    assert True\n"
)


def test_module_level_nameerror_abstains(verifier, tmp_path, monkeypatch):
    """Done-When 1/3: pytest reports a collection error; the module's selected
    tests are marked and the suite abstains rather than refuting."""
    run_dir = _make_run_dir(tmp_path, monkeypatch, SUITE_MODULE_ERROR)

    rc, payload = _payload(verifier, run_dir)

    assert rc == 1
    assert payload["pass"] is False
    assert payload["verdict"] == "unverified", payload["verdict"]
    assert payload["status"] == "unverified", payload.get("status")
    assert payload["failure_kind"] == "harness", payload.get("failure_kind")
    assert any("test_x" in failure["test"] for failure in payload["failures"])
    assert (run_dir / REPORT).is_file()


def test_unparsable_spec_file_abstains(verifier, tmp_path, monkeypatch):
    """Done-When 1: a SyntaxError in a spec file never reaches pytest, but it is
    still the author's own broken code — so it abstains instead of refuting."""
    run_dir = _make_run_dir(tmp_path, monkeypatch, "def test_x(:\n    pass\n")

    rc, payload = _payload(verifier, run_dir)

    assert rc == 1
    assert payload["pass"] is False
    assert payload["verdict"] == "unverified", payload["verdict"]
    assert payload["status"] == "unverified", payload.get("status")
    assert payload["failure_kind"] == "harness", payload.get("failure_kind")
    assert payload["failed_checks"] == ["spec-tests-parse"]
    assert (run_dir / REPORT).is_file()
