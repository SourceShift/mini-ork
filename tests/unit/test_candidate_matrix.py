"""Unit tests for ``mini_ork.verify.candidate_matrix`` (VF-K17b, hardened K17b2).

Hermetic: tmp_path trees, a fake ``python`` executable for most invocation
probes, real pytest subprocesses for the untrusted-code/-output probes, and
hand-built status dicts for the statistics. No network and no model.

VF-K17b2 replaced the ``-rA`` stdout parser with JUnit XML, so the fake python
writes a JUnit artifact to the ``--junitxml=`` path instead of printing
short-summary lines.
"""

from __future__ import annotations

import json
import os
import time
import xml.etree.ElementTree as ET

import pytest

import mini_ork.verify.candidate_matrix as cm

# A fake ``python`` executable. It records each invocation (argv, cwd, env) to
# a log beside itself, then writes a JUnit XML artifact to the ``--junitxml=``
# path and exits with the configured code. Cases are filtered to the ids named
# on the command line, so a single-id rerun sees only that id -- like pytest.
_FAKE_PY = '''#!/usr/bin/env python3
import json
import os
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "config.json"), encoding="utf-8") as handle:
    config = json.load(handle)
with open(os.path.join(here, "log.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "env": dict(os.environ),
    }) + "\\n")

mode = config.get("mode", "junit")
if mode == "sleep":
    time.sleep(float(config.get("sleep", 5.0)))
    sys.exit(0)
if mode == "exit":
    sys.exit(int(config.get("code", 7)))

requested = [arg for arg in sys.argv[1:] if "::" in arg]
xml_path = None
for arg in sys.argv[1:]:
    if arg.startswith("--junitxml="):
        xml_path = arg.split("=", 1)[1]


def full_id(case):
    file_part = case.get("file", "")
    module = file_part[:-3].replace("/", ".") if file_part.endswith(".py") else file_part
    classname = case.get("classname", "")
    suffix = classname[len(module) + 1:] if classname.startswith(module + ".") else ""
    return file_part + ("::" + suffix if suffix else "") + "::" + case["name"]


cases = [case for case in config.get("cases", []) if not requested or full_id(case) in requested]
if xml_path is not None and config.get("write_xml", True):
    if config.get("xml_raw") is not None:
        payload = config["xml_raw"]
    else:
        parts = ['<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite>']
        for case in cases:
            attrs = 'classname="{}" name="{}" file="{}"'.format(
                case.get("classname", ""), case["name"], case.get("file", ""))
            status = case.get("status", "passed")
            if status == "passed":
                parts.append("<testcase {} />".format(attrs))
            elif status == "failed":
                parts.append('<testcase {}><failure message="boom">x</failure></testcase>'.format(attrs))
            elif status == "error":
                parts.append('<testcase {}><error message="boom">x</error></testcase>'.format(attrs))
            elif status == "skipped":
                parts.append('<testcase {}><skipped type="pytest.skip" message="skip" /></testcase>'.format(attrs))
            elif status == "xfail":
                parts.append('<testcase {}><skipped type="pytest.xfail" message="" /></testcase>'.format(attrs))
            elif status == "xpass":
                parts.append('<testcase {}><skipped type="pytest.xpass" message="" /></testcase>'.format(attrs))
            else:
                raise SystemExit("unknown fake status: " + status)
        parts.append("</testsuite></testsuites>")
        payload = "".join(parts)
    with open(xml_path, "w", encoding="utf-8") as handle:
        handle.write(payload)
code = config.get("code")
if code is None:
    code = 0 if cases else 4
sys.exit(int(code))
'''


class FakePython:
    """Configurable stand-in for the python executable ``run_tests`` spawns."""

    def __init__(self, directory):
        self.directory = directory
        self.exe = str(directory / "fakepython")

    def configure(self, **config):
        (self.directory / "config.json").write_text(json.dumps(config), encoding="utf-8")
        log = self.directory / "log.jsonl"
        if log.exists():
            log.unlink()

    def log(self):
        path = self.directory / "log.jsonl"
        if not path.exists():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line
        ]


@pytest.fixture
def fake_python(tmp_path):
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    executable = bin_dir / "fakepython"
    executable.write_text(_FAKE_PY, encoding="utf-8")
    executable.chmod(0o755)
    return FakePython(bin_dir)


def _case(file_part, name, status="passed", classname=None):
    """A fake testcase; ``classname`` defaults to pytest's module dotted path."""

    module = file_part[:-3].replace("/", ".") if file_part.endswith(".py") else file_part
    return {
        "file": file_part,
        "name": name,
        "status": status,
        "classname": module if classname is None else classname,
    }


def _tree_with(tmp_path, *names):
    tree = tmp_path / "tree"
    tree.mkdir()
    for name in names:
        (tree / name).write_text("def test_placeholder():\n    assert True\n", encoding="utf-8")
    return tree


def _snapshot(root):
    """Every filesystem entry under ``root`` as relative paths (post-order)."""

    found = set()
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            found.add(os.path.relpath(os.path.join(dirpath, name), root))
    return found


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


def test_module_constants():
    assert cm.SCHEMA == "mini-ork.candidate-matrix/v1"
    assert cm.DEFAULT_TIMEOUT_S == 300.0
    # VF-K17b2: the vocabulary grew (invalid ids, xfail/xpass markers) but the
    # five original values -- and the document shape -- are unchanged.
    assert cm.STATUSES == (
        "passed",
        "failed",
        "error",
        "skipped",
        "missing",
        "invalid",
        "xfail",
        "xpass",
    )


# ---------------------------------------------------------------------------
# overlap_tests
# ---------------------------------------------------------------------------


def test_overlap_tests_sorted_deduped_around_log_lines(tmp_path):
    run_dir = tmp_path / "run-c1"
    run_dir.mkdir()
    (run_dir / "verifier_test.json").write_text(
        "[test] cmd: python3 -m pytest -q tests/unit/test_thing.py\n"
        "[test] exit: 1\n"
        '{"replay": {"overlap": ["test_b.py::test_two", "test_a.py::test_one", '
        '"test_b.py::test_two"]}}\n',
        encoding="utf-8",
    )
    assert cm.overlap_tests(str(run_dir)) == [
        "test_a.py::test_one",
        "test_b.py::test_two",
    ]


def test_overlap_tests_absent_or_garbage_is_empty(tmp_path):
    empty = tmp_path / "run-empty"
    empty.mkdir()
    assert cm.overlap_tests(str(empty)) == []
    assert cm.overlap_tests(str(tmp_path / "no-such-run")) == []
    garbage = tmp_path / "run-garbage"
    garbage.mkdir()
    (garbage / "verifier_test.json").write_text("not json\nnor this\n", encoding="utf-8")
    assert cm.overlap_tests(str(garbage)) == []


# ---------------------------------------------------------------------------
# run_tests: statuses come from JUnit XML
# ---------------------------------------------------------------------------


def test_run_tests_maps_junit_statuses_with_params_classes_and_xfail(tmp_path, fake_python):
    tree = _tree_with(tmp_path, "test_x.py")
    fake_python.configure(
        cases=[
            _case("test_x.py", "test_plain", "passed"),
            _case("test_x.py", "test_param[a b]", "passed"),
            _case("test_x.py", "test_param2[a b]", "failed"),
            _case("test_x.py", "test_err", "error"),
            _case("test_x.py", "test_skip", "skipped"),
            _case("test_x.py", "test_xfail", "xfail"),
            # Real XPASS shapes are pinned against a real pytest run by
            # test_real_pytest_xfail_and_xpass_shapes; pytest never writes a
            # bare type="pytest.xpass", so there is no synthetic case here.
            _case("test_x.py", "test_method", "passed", classname="test_x.TestKlass"),
        ]
    )
    ids = [
        "test_x.py::test_plain",
        "test_x.py::test_param[a b]",
        "test_x.py::test_param2[a b]",
        "test_x.py::test_err",
        "test_x.py::test_skip",
        "test_x.py::test_xfail",
        "test_x.py::TestKlass::test_method",
    ]
    assert cm.run_tests(str(tree), ids, python=fake_python.exe) == {
        "test_x.py::test_plain": "passed",
        "test_x.py::test_param[a b]": "passed",
        "test_x.py::test_param2[a b]": "failed",
        "test_x.py::test_err": "error",
        "test_x.py::test_skip": "skipped",
        "test_x.py::test_xfail": "xfail",
        "test_x.py::TestKlass::test_method": "passed",
    }
    # One file -> one grouped invocation, no reruns.
    assert len(fake_python.log()) == 1


def test_case_status_maps_junit_shapes():
    """Pin each shape pytest 8.x writes (and the xpass marker it never does)."""

    def case(inner=""):
        return ET.fromstring(
            '<testcase classname="t" name="t" file="t.py">{}</testcase>'.format(inner)
        )

    # A non-strict XPASS is a bare <testcase>.
    assert cm._case_status(case()) == "passed"
    # A strict XPASS is a <failure message="[XPASS(strict)] ...">.
    assert (
        cm._case_status(case('<failure message="[XPASS(strict)] ">up</failure>'))
        == "failed"
    )
    assert cm._case_status(case('<skipped type="pytest.xfail" message="" />')) == "xfail"
    assert cm._case_status(case('<skipped type="pytest.skip" message="s" />')) == "skipped"
    assert cm._case_status(case('<error message="boom">x</error>')) == "error"
    # Teardown error plus failure: the error wins.
    assert (
        cm._case_status(
            case('<failure message="f">x</failure><error message="e">x</error>')
        )
        == "error"
    )
    # pytest writes no bare pytest.xpass, but honour the marker if a reporter
    # ever emits it.
    assert cm._case_status(case('<skipped type="pytest.xpass" message="" />')) == "xpass"


_XFAIL_MODULE = """
import pytest


@pytest.mark.xfail
def test_xfail():
    assert False


@pytest.mark.xfail(strict=True)
def test_xpass_strict():
    assert True


@pytest.mark.xfail
def test_xpass_nonstrict():
    assert True
"""


def test_real_pytest_xfail_and_xpass_shapes(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "x.py").write_text(_XFAIL_MODULE, encoding="utf-8")
    ids = ["x.py::test_xfail", "x.py::test_xpass_strict", "x.py::test_xpass_nonstrict"]
    assert cm.run_tests(str(tree), ids) == {
        "x.py::test_xfail": "xfail",
        "x.py::test_xpass_strict": "failed",  # strict XPASS is a failure
        "x.py::test_xpass_nonstrict": "passed",  # non-strict XPASS is a pass
    }


def test_run_tests_unreported_id_is_missing(tmp_path, fake_python):
    tree = _tree_with(tmp_path, "test_x.py")
    fake_python.configure(cases=[_case("test_x.py", "test_a", "passed")])
    statuses = cm.run_tests(
        str(tree), ["test_x.py::test_a", "test_x.py::test_b"], python=fake_python.exe
    )
    # test_b is not in the grouped artifact; the single-id rerun collects
    # nothing (fake exits 4), so the honest status is "missing".
    assert statuses == {"test_x.py::test_a": "passed", "test_x.py::test_b": "missing"}


def test_run_tests_one_invocation_per_file_flags_cwd_env_and_junit(tmp_path, fake_python):
    tree = _tree_with(tmp_path, "test_x.py", "test_y.py")
    fake_python.configure(
        cases=[
            _case("test_x.py", "test_a", "passed"),
            _case("test_x.py", "test_b", "passed"),
            _case("test_y.py", "test_c", "passed"),
        ]
    )
    ids = ["test_x.py::test_a", "test_x.py::test_b", "test_y.py::test_c"]
    assert cm.run_tests(str(tree), ids, python=fake_python.exe) == {
        "test_x.py::test_a": "passed",
        "test_x.py::test_b": "passed",
        "test_y.py::test_c": "passed",
    }
    entries = fake_python.log()
    # Grouped by file: one pytest per file, test_x.py before test_y.py.
    assert len(entries) == 2
    per_file = [entry["argv"] for entry in entries]
    assert per_file[0][-2:] == ["test_x.py::test_a", "test_x.py::test_b"]
    assert per_file[1][-1:] == ["test_y.py::test_c"]
    for entry in entries:
        argv = entry["argv"]
        assert argv[:2] == ["-m", "pytest"]
        assert "-p" in argv and "no:cacheprovider" in argv
        assert "-q" in argv
        assert "-o" in argv and "junit_family=xunit1" in argv
        junit = [arg for arg in argv if arg.startswith("--junitxml=")]
        assert len(junit) == 1
        # '--' ends pytest's option parsing before any id: an id can never be
        # read as a pytest option (F1).
        assert "--" in argv
        separator = argv.index("--")
        assert all("::" not in arg for arg in argv[:separator])
        assert all("::" in arg for arg in argv[separator + 1:])
        assert entry["cwd"] == str(tree)
        # The artifact lives outside the candidate tree.
        assert not junit[0].split("=", 1)[1].startswith(str(tree) + os.sep)
        assert entry["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
        # Statuses never depend on stdout: no -rA summary parser is invoked.
        assert "-rA" not in argv


def test_run_tests_missing_file_is_prefiltered_to_missing(tmp_path, fake_python):
    tree = _tree_with(tmp_path, "test_here.py")
    fake_python.configure(cases=[_case("test_here.py", "test_ok", "passed")])
    statuses = cm.run_tests(
        str(tree),
        ["test_here.py::test_ok", "test_gone.py::test_x"],
        python=fake_python.exe,
    )
    assert statuses == {
        "test_here.py::test_ok": "passed",
        "test_gone.py::test_x": "missing",
    }
    # The absent file never reaches pytest.
    entries = fake_python.log()
    assert len(entries) == 1
    assert entries[0]["argv"][-1] == "test_here.py::test_ok"


def test_run_tests_empty_ids_returns_empty(tmp_path):
    tree = _tree_with(tmp_path, "test_x.py")
    assert cm.run_tests(str(tree), []) == {}


# ---------------------------------------------------------------------------
# run_tests: ids confined to the tree
# ---------------------------------------------------------------------------


def test_escaping_ids_are_invalid_and_not_executed(tmp_path, fake_python):
    tree = _tree_with(tmp_path, "inside.py")
    fake_python.configure(cases=[_case("inside.py", "test_inside", "passed")])
    outside = tmp_path / "outside.py"
    outside.write_text("def test_outside():\n    assert True\n", encoding="utf-8")
    ids = [
        "../outside.py::test_outside",
        f"{outside}::test_outside",
        "inside.py::test_inside",
    ]

    statuses = cm.run_tests(str(tree), ids, python=fake_python.exe)

    assert statuses == {
        "../outside.py::test_outside": "invalid",
        f"{outside}::test_outside": "invalid",
        "inside.py::test_inside": "passed",
    }
    entries = fake_python.log()
    assert len(entries) == 1
    assert entries[0]["argv"][-1] == "inside.py::test_inside"


def test_symlink_escape_is_invalid_and_not_executed(tmp_path, fake_python):
    tree = _tree_with(tmp_path, "inside.py")
    fake_python.configure(cases=[_case("inside.py", "test_inside", "passed")])
    outside = tmp_path / "outside.py"
    outside.write_text("def test_outside():\n    assert True\n", encoding="utf-8")
    os.symlink(str(outside), str(tree / "link.py"))

    statuses = cm.run_tests(
        str(tree), ["link.py::test_outside", "inside.py::test_inside"], python=fake_python.exe
    )

    assert statuses["link.py::test_outside"] == "invalid"
    assert statuses["inside.py::test_inside"] == "passed"
    entries = fake_python.log()
    assert len(entries) == 1
    assert entries[0]["argv"][-1] == "inside.py::test_inside"


def test_option_shaped_id_is_invalid_and_never_executed(tmp_path):
    """An id whose file part starts with '-' is invalid, not a pytest option.

    A ``--basetemp=<dir outside the tree>`` id whose literal relative path
    exists inside the tree passes every path-confinement check, so without a
    leading-dash rejection it would reach argv and let pytest interpret it as
    an option (deleting / writing outside the tree). This pins both guards:
    the id is ``invalid`` and it is never passed to the child.
    """

    tree = tmp_path / "tree"
    tree.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    precious = outside / "precious.txt"
    precious.write_text("keep", encoding="utf-8")

    option_id = f"--basetemp={outside}::test_a"
    # Make the file part resolve to a real file inside the tree, so only the
    # leading-dash rule -- not the missing-file prefilter -- can save us.
    target = tree / option_id.split("::", 1)[0]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("def test_a():\n    assert True\n", encoding="utf-8")
    before = _snapshot(tree)

    statuses = cm.run_tests(str(tree), [option_id])

    assert statuses == {option_id: "invalid"}
    assert precious.read_text(encoding="utf-8") == "keep"
    assert _snapshot(tree) == before


# ---------------------------------------------------------------------------
# Ids with '::' inside parameters, and a nested rootdir
# ---------------------------------------------------------------------------


def test_split_id_peels_parameter_suffix_before_splitting_classes():
    assert cm._split_id("test_k.py::TestK::test_m[a::b]") == (
        "test_k.py",
        ("TestK",),
        "test_m[a::b]",
    )
    assert cm._split_id("test_x.py::test_param[a b]") == (
        "test_x.py",
        (),
        "test_param[a b]",
    )
    assert cm._split_id("test_x.py::TestKlass::test_method") == (
        "test_x.py",
        ("TestKlass",),
        "test_method",
    )


_CLASS_PARAM_MODULE = """
import pytest


class TestK:
    @pytest.mark.parametrize("value", ["a::b"])
    def test_m(self, value):
        assert value == "a::b"
"""


def test_real_class_method_param_containing_double_colon(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "test_k.py").write_text(_CLASS_PARAM_MODULE, encoding="utf-8")
    test_id = "test_k.py::TestK::test_m[a::b]"
    assert cm.run_tests(str(tree), [test_id]) == {test_id: "passed"}


def test_real_nested_pytest_ini_rootdir_below_tree(tmp_path):
    """A nested pytest.ini makes the JUnit classname drop the id's prefix."""

    tree = tmp_path / "tree"
    sub = tree / "sub"
    sub.mkdir(parents=True)
    (sub / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (sub / "test_s.py").write_text("def test_s():\n    assert True\n", encoding="utf-8")
    test_id = "sub/test_s.py::test_s"
    assert cm.run_tests(str(tree), [test_id]) == {test_id: "passed"}


# ---------------------------------------------------------------------------
# run_tests: the child environment is scrubbed
# ---------------------------------------------------------------------------


_ENVDUMP_MODULE = '''
import json
import os


def test_envdump():
    with open({dump!r}, "w", encoding="utf-8") as handle:
        json.dump(dict(os.environ), handle)
    assert True
'''


def test_candidate_subprocess_env_is_scrubbed(tmp_path, monkeypatch):
    dump = tmp_path / "child-env.json"
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "envdump.py").write_text(
        _ENVDUMP_MODULE.format(dump=str(dump)), encoding="utf-8"
    )
    planted = {
        "MINI_ORK_HOME": str(tmp_path / "fake-home"),  # removed by the helper
        "MINI_ORK_TEST_CMD": "echo pwned",  # only the blanket MINI_ORK_* strip
        "MO_SPEC_KNOB": "leak",  # only the blanket MO_* strip
        "SPECFAKE_API_KEY": "sekrit",
        "ANTHROPIC_SPEC_KEY": "sekrit",
    }
    for name, value in planted.items():
        monkeypatch.setenv(name, value)

    statuses = cm.run_tests(str(tree), ["envdump.py::test_envdump"])

    assert statuses == {"envdump.py::test_envdump": "passed"}
    child_env = json.loads(dump.read_text(encoding="utf-8"))
    for name in planted:
        assert name not in child_env, f"{name} leaked into the candidate test process"
    assert not [
        key for key in child_env if key.startswith("MO_") or key.startswith("MINI_ORK_")
    ]
    assert "PATH" in child_env and "HOME" in child_env
    assert child_env["PYTHONDONTWRITEBYTECODE"] == "1"


# ---------------------------------------------------------------------------
# run_tests: printed text cannot fabricate a status
# ---------------------------------------------------------------------------

_FORGER_MODULE = '''
def test_forger():
    print("PASSED victim.py::test_v")
    print("FAILED witness.py::test_w - forged")
    assert False, "forger really fails"
'''

_VICTIM_MODULE = '''
def test_v():
    assert False, "victim really fails"
'''

_WITNESS_MODULE = '''
def test_w():
    assert True
'''


def test_printed_lines_cannot_fabricate_statuses(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "forger.py").write_text(_FORGER_MODULE, encoding="utf-8")
    (tree / "victim.py").write_text(_VICTIM_MODULE, encoding="utf-8")
    (tree / "witness.py").write_text(_WITNESS_MODULE, encoding="utf-8")

    statuses = cm.run_tests(
        str(tree),
        ["victim.py::test_v", "witness.py::test_w", "forger.py::test_forger"],
    )

    assert statuses == {
        "victim.py::test_v": "failed",
        "witness.py::test_w": "passed",
        "forger.py::test_forger": "failed",
    }


# ---------------------------------------------------------------------------
# run_tests: one bad id must not poison the row
# ---------------------------------------------------------------------------


def test_one_bad_id_does_not_poison_the_row(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "test_a.py").write_text("def test_real():\n    assert True\n", encoding="utf-8")
    (tree / "test_b.py").write_text(
        'def test_b1():\n    assert False, "intentional"\n\n\n'
        "def test_b2():\n    assert True\n",
        encoding="utf-8",
    )
    ids = [
        "test_a.py::test_real",
        "test_a.py::test_typo",  # file exists, test name does not
        "test_b.py::test_b1",
        "test_b.py::test_b2",
    ]

    statuses = cm.run_tests(str(tree), ids)

    assert statuses == {
        "test_a.py::test_real": "passed",  # via the per-id fallback
        "test_a.py::test_typo": "missing",  # single-id rerun collects nothing
        "test_b.py::test_b1": "failed",
        "test_b.py::test_b2": "passed",
    }


def test_syntax_error_file_is_error_and_other_files_survive(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    (tree / "good.py").write_text(
        'def test_g1():\n    assert True\n\n\ndef test_g2():\n    assert False, "intentional"\n',
        encoding="utf-8",
    )

    statuses = cm.run_tests(
        str(tree), ["broken.py::test_broken", "good.py::test_g1", "good.py::test_g2"]
    )

    # The file-level collection error is "error", never "missing" or a pass.
    assert statuses == {
        "broken.py::test_broken": "error",
        "good.py::test_g1": "passed",
        "good.py::test_g2": "failed",
    }


# ---------------------------------------------------------------------------
# run_tests: failure modes are never passes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (2, "error"),
        (7, "error"),
        (4, "missing"),  # pytest never found the id
        (5, "missing"),  # pytest collected nothing
    ],
)
def test_run_tests_odd_exit_is_never_a_pass(tmp_path, fake_python, code, expected):
    tree = _tree_with(tmp_path, "test_x.py")
    fake_python.configure(write_xml=False, code=code)
    ids = ["test_x.py::test_a", "test_x.py::test_b"]
    assert cm.run_tests(str(tree), ids, python=fake_python.exe) == {
        test_id: expected for test_id in ids
    }


def test_run_tests_malformed_junit_is_error(tmp_path, fake_python):
    tree = _tree_with(tmp_path, "test_x.py")
    fake_python.configure(xml_raw="<testsuites><testcase", code=0)
    assert cm.run_tests(str(tree), ["test_x.py::test_a"], python=fake_python.exe) == {
        "test_x.py::test_a": "error"
    }


def test_run_tests_timeout_marks_every_id_error(tmp_path, fake_python):
    tree = _tree_with(tmp_path, "test_x.py")
    fake_python.configure(mode="sleep", sleep=5.0)
    ids = ["test_x.py::test_a", "test_x.py::test_b"]
    started = time.monotonic()
    statuses = cm.run_tests(str(tree), ids, python=fake_python.exe, timeout_s=0.5)
    assert statuses == {test_id: "error" for test_id in ids}
    assert time.monotonic() - started < 4.0


def test_run_tests_unlaunchable_python_is_error(tmp_path):
    tree = _tree_with(tmp_path, "test_x.py")
    statuses = cm.run_tests(
        str(tree), ["test_x.py::test_a"], python=str(tmp_path / "no-such-python")
    )
    assert statuses == {"test_x.py::test_a": "error"}


def test_run_tests_leaves_the_tree_untouched(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "t.py").write_text(
        'def test_ok():\n    assert True\n\n\ndef test_bad():\n    assert False, "x"\n',
        encoding="utf-8",
    )
    before = _snapshot(tree)

    statuses = cm.run_tests(str(tree), ["t.py::test_ok", "t.py::test_bad"])

    assert statuses == {"t.py::test_ok": "passed", "t.py::test_bad": "failed"}
    # The JUnit artifact went to a temp dir outside the tree; no cache or
    # bytecode file may land inside it.
    assert _snapshot(tree) == before


# ---------------------------------------------------------------------------
# _stats
# ---------------------------------------------------------------------------


def test_stats_discriminating_distinguishability_base_failing_toxic_origin():
    base = {"t::a": "failed", "t::b": "passed", "t::c": "passed", "t::d": "failed"}
    matrix = {
        "t::a": {"c1": "passed", "c2": "failed"},
        "t::b": {"c1": "failed", "c2": "failed"},
        "t::c": {"c1": "passed", "c2": "passed"},
        "t::d": {"c1": "skipped", "c2": "error"},
    }
    origin = {
        "t::a": ["c2", "c1", "c1"],
        "t::b": ["c1"],
        "t::c": ["c1", "c2"],
        "t::d": ["c2"],
    }
    stats = cm._stats(base, matrix, origin)
    assert stats["discriminating"] == ["t::a"]
    assert stats["distinguishability"] == pytest.approx(0.25)
    assert stats["base_failing"] == ["t::a", "t::d"]
    assert stats["toxic"] == ["t::b"]
    assert stats["origin"]["t::a"] == ["c1", "c2"]


def test_stats_toxic_ignores_candidates_that_did_not_run_the_test():
    stats = cm._stats(
        {"t::m": "passed"},
        {"t::m": {"c1": "failed", "c2": "missing"}},
        {"t::m": ["c1", "c2"]},
    )
    assert stats["toxic"] == ["t::m"]


def test_stats_toxic_needs_a_candidate_that_ran_it():
    stats = cm._stats(
        {"t::m": "passed"},
        {"t::m": {"c1": "missing"}},
        {"t::m": ["c1"]},
    )
    assert stats["toxic"] == []


def test_stats_no_tests():
    stats = cm._stats({}, {}, {})
    assert stats == {
        "discriminating": [],
        "distinguishability": None,
        "base_failing": [],
        "toxic": [],
        "origin": {},
    }


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------


def test_build_runs_union_everywhere_and_reports_origin(tmp_path, monkeypatch):
    base = tmp_path / "base"
    tree_one = tmp_path / "tree-one"
    tree_two = tmp_path / "tree-two"
    for directory in (base, tree_one, tree_two):
        directory.mkdir()
    table = {
        str(base): {"t::a": "failed", "t::b": "passed"},
        str(tree_one): {"t::a": "passed", "t::b": "failed"},
        str(tree_two): {"t::a": "failed", "t::b": "failed"},
    }
    calls = []

    def fake_run_tests(tree, test_ids, *, python=None, timeout_s=cm.DEFAULT_TIMEOUT_S):
        calls.append((str(tree), list(test_ids)))
        return {
            test_id: table.get(str(tree), {}).get(test_id, "missing")
            for test_id in test_ids
        }

    monkeypatch.setattr(cm, "run_tests", fake_run_tests)
    doc = cm.build(
        str(base),
        {"c1": (str(tree_one), ["t::b", "t::a"]), "c2": (str(tree_two), ["t::a"])},
        python="PY",
        timeout_s=3.0,
    )
    assert doc["schema"] == cm.SCHEMA
    assert doc["tests"] == ["t::a", "t::b"]
    # c2's overlap never listed t::b, yet the union still runs it in c2's tree
    # (a status, not a blank cell).
    assert doc["matrix"] == {
        "t::a": {"c1": "passed", "c2": "failed"},
        "t::b": {"c1": "failed", "c2": "failed"},
    }
    assert doc["origin"] == {"t::a": ["c1", "c2"], "t::b": ["c1"]}
    assert doc["base_failing"] == ["t::a"]
    assert doc["discriminating"] == ["t::a"]
    assert doc["toxic"] == ["t::b"]
    assert len(calls) == 3
    for _tree, ids in calls:
        assert ids == ["t::a", "t::b"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_parse_candidate_arg():
    assert cm._parse_candidate_arg("c1=/tmp/tree:/tmp/run") == (
        "c1",
        "/tmp/tree",
        "/tmp/run",
    )
    for bad in ("no-equals", "=tree:run", "c1=tree-without-run-dir", "c1=:run", "c1=tree:"):
        with pytest.raises(ValueError):
            cm._parse_candidate_arg(bad)


def test_main_forwards_candidates_and_writes_out(tmp_path, monkeypatch, capsys):
    seen = {}

    def fake_build_from_run_dirs(base, run_dirs, **kwargs):
        seen["base"] = base
        seen["run_dirs"] = run_dirs
        seen["kwargs"] = kwargs
        return {"schema": cm.SCHEMA, "tests": []}

    monkeypatch.setattr(cm, "build_from_run_dirs", fake_build_from_run_dirs)
    out = tmp_path / "matrix.json"
    code = cm.main(
        [
            "--base", "B",
            "--candidate", "c1=T1:R1",
            "--candidate", "c2=T2:R2",
            "--python", "PY",
            "--timeout", "5",
            "--out", str(out),
        ]
    )
    assert code == 0
    assert seen["base"] == "B"
    assert seen["run_dirs"] == {"c1": ("T1", "R1"), "c2": ("T2", "R2")}
    assert seen["kwargs"] == {"python": "PY", "timeout_s": 5.0}
    printed = json.loads(capsys.readouterr().out)
    assert printed["schema"] == cm.SCHEMA
    assert json.loads(out.read_text(encoding="utf-8")) == printed


@pytest.mark.parametrize(
    "argv",
    [
        ["--candidate", "c1=x:y"],  # missing --base
        ["--base", "B", "--candidate", "no-equals"],
        ["--base", "B", "--candidate", "c1=tree-without-run-dir"],
        ["--base", "B", "--candidate", "c1=T1:R1", "--candidate", "c1=T2:R2"],
    ],
)
def test_main_usage_errors_exit_two(argv):
    with pytest.raises(SystemExit) as excinfo:
        cm.main(argv)
    assert excinfo.value.code == 2
