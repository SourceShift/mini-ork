"""Unit tests for ``mini_ork.verify.candidate_matrix`` (VF-K17b).

Hermetic: tmp_path trees, a fake ``python`` executable for the invocation,
status and failure-mode probes, and hand-built status dicts for the statistics.
No network and no model.
"""

from __future__ import annotations

import json
import time

import pytest

import mini_ork.verify.candidate_matrix as cm

# A fake ``python`` executable. It records how it was invoked to a log beside
# itself, then either prints canned ``-rA`` short-summary lines, sleeps past a
# timeout, or exits with a configured code.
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
        "dontwritebytecode": os.environ.get("PYTHONDONTWRITEBYTECODE"),
    }) + "\\n")

mode = config.get("mode", "summary")
if mode == "sleep":
    time.sleep(float(config.get("sleep", 5.0)))
    sys.exit(0)
if mode == "exit":
    sys.exit(int(config.get("code", 7)))
for line in config.get("lines", []):
    print(line)
sys.exit(0)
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


def _tree_with(tmp_path, *names):
    tree = tmp_path / "tree"
    tree.mkdir()
    for name in names:
        (tree / name).write_text("def test_placeholder():\n    assert True\n", encoding="utf-8")
    return tree


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


def test_module_constants():
    assert cm.SCHEMA == "mini-ork.candidate-matrix/v1"
    assert cm.DEFAULT_TIMEOUT_S == 300.0
    assert cm.STATUSES == ("passed", "failed", "error", "skipped", "missing")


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
# run_tests: parsing
# ---------------------------------------------------------------------------


def test_run_tests_parses_statuses_with_param_ids_and_reasons(tmp_path, fake_python):
    tree = _tree_with(tmp_path, "test_x.py")
    fake_python.configure(
        lines=[
            "PASSED test_x.py::test_plain",
            "PASSED test_x.py::test_param[a b]",
            "FAILED test_x.py::test_param2[a b] - AssertionError: boom",
            "ERROR test_x.py::test_err - RuntimeError: fixture blew up",
            "SKIPPED test_x.py::test_skip",
        ]
    )
    ids = [
        "test_x.py::test_plain",
        "test_x.py::test_param[a b]",
        "test_x.py::test_param2[a b]",
        "test_x.py::test_err",
        "test_x.py::test_skip",
    ]
    assert cm.run_tests(str(tree), ids, python=fake_python.exe) == {
        "test_x.py::test_plain": "passed",
        "test_x.py::test_param[a b]": "passed",
        "test_x.py::test_param2[a b]": "failed",
        "test_x.py::test_err": "error",
        "test_x.py::test_skip": "skipped",
    }


def test_run_tests_unreported_id_is_missing(tmp_path, fake_python):
    tree = _tree_with(tmp_path, "test_x.py")
    fake_python.configure(lines=["PASSED test_x.py::test_a"])
    statuses = cm.run_tests(
        str(tree), ["test_x.py::test_a", "test_x.py::test_b"], python=fake_python.exe
    )
    assert statuses == {"test_x.py::test_a": "passed", "test_x.py::test_b": "missing"}


def test_run_tests_one_invocation_flags_cwd_env(tmp_path, fake_python):
    tree = _tree_with(tmp_path, "test_x.py")
    fake_python.configure(
        lines=["PASSED test_x.py::test_a", "PASSED test_x.py::test_b"]
    )
    ids = ["test_x.py::test_a", "test_x.py::test_b"]
    assert cm.run_tests(str(tree), ids, python=fake_python.exe) == {
        "test_x.py::test_a": "passed",
        "test_x.py::test_b": "passed",
    }
    entries = fake_python.log()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["argv"][:2] == ["-m", "pytest"]
    assert "-rA" in entry["argv"]
    assert "-p" in entry["argv"] and "no:cacheprovider" in entry["argv"]
    assert "-q" in entry["argv"]
    assert entry["argv"][entry["argv"].index("-q") + 1 :] == ids
    assert entry["cwd"] == str(tree)
    assert entry["dontwritebytecode"] == "1"


def test_run_tests_missing_file_is_prefiltered_to_missing(tmp_path, fake_python):
    tree = _tree_with(tmp_path, "test_here.py")
    fake_python.configure(lines=["PASSED test_here.py::test_ok"])
    statuses = cm.run_tests(
        str(tree),
        ["test_here.py::test_ok", "test_gone.py::test_x"],
        python=fake_python.exe,
    )
    assert statuses == {
        "test_here.py::test_ok": "passed",
        "test_gone.py::test_x": "missing",
    }
    # The absent file never reaches pytest, so the run is not poisoned into a
    # run-wide error.
    entries = fake_python.log()
    assert len(entries) == 1
    argv = entries[0]["argv"]
    assert argv[argv.index("-q") + 1 :] == ["test_here.py::test_ok"]


def test_run_tests_empty_ids_returns_empty(tmp_path):
    tree = _tree_with(tmp_path, "test_x.py")
    assert cm.run_tests(str(tree), []) == {}


# ---------------------------------------------------------------------------
# run_tests: failure modes are never passes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", [2, 4, 7])
def test_run_tests_odd_exit_marks_every_id_error(tmp_path, fake_python, code):
    tree = _tree_with(tmp_path, "test_x.py")
    fake_python.configure(mode="exit", code=code)
    ids = ["test_x.py::test_a", "test_x.py::test_b"]
    assert cm.run_tests(str(tree), ids, python=fake_python.exe) == {
        test_id: "error" for test_id in ids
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
