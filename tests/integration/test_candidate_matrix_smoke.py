"""Integration smoke test for ``mini_ork.verify.candidate_matrix`` (VF-K17b).

Real pytest subprocesses, no model. A base tree implements ``median`` correctly
for odd lengths and incorrectly for even lengths; three candidate trees patch
it:

* C1 -- the correct median (even and odd);
* C2 -- special-cases the exact input ``[1, 2, 3, 4]`` only;
* C3 -- always averages the two middle values (right for even, wrong for odd).

Each candidate proves its fix with its own test file. Those files are copied
into every tree so the union can run everywhere -- except C2's test file, which
is deliberately left out of C3's tree so one cell must report ``missing``.
Fake run directories list each candidate's proving ids as ``replay.overlap``;
the matrix those produce must rank C1 above C2 and C3 through ``select.rank``.
"""

from __future__ import annotations

import json

import pytest

import mini_ork.verify.candidate_matrix as cm
import mini_ork.verify.select as select

# Base: correct for odd lengths, buggy for even lengths (returns the upper
# middle instead of the average of the two middle values).
CALC_BASE = "def median(xs):\n    s = sorted(xs)\n    return s[len(s) // 2]\n"

# C1: the correct median.
CALC_C1 = (
    "def median(xs):\n"
    "    s = sorted(xs)\n"
    "    n = len(s)\n"
    "    if n % 2:\n"
    "        return s[n // 2]\n"
    "    return (s[n // 2 - 1] + s[n // 2]) / 2\n"
)

# C2: special-cases the exact input [1, 2, 3, 4] only.
CALC_C2 = (
    "def median(xs):\n"
    "    if list(xs) == [1, 2, 3, 4]:\n"
    "        return 2.5\n"
    "    s = sorted(xs)\n"
    "    return s[len(s) // 2]\n"
)

# C3: always averages the two middle values -- right for even, wrong for odd.
CALC_C3 = (
    "def median(xs):\n"
    "    s = sorted(xs)\n"
    "    return (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2\n"
)

TEST_C1 = (
    "from calc import median\n"
    "\n"
    "\n"
    "def test_even():\n"
    "    assert median([1, 2, 3, 4]) == 2.5\n"
    "    assert median([2, 4]) == 3.0\n"
    "\n"
    "\n"
    "def test_odd():\n"
    "    assert median([1, 2, 3]) == 2\n"
)

TEST_C2 = (
    "from calc import median\n"
    "\n"
    "\n"
    "def test_exact():\n"
    "    assert median([1, 2, 3, 4]) == 2.5\n"
)

TEST_C3 = (
    "from calc import median\n"
    "\n"
    "\n"
    "def test_even_avg():\n"
    "    assert median([1, 2, 3, 4]) == 2.5\n"
    "    assert median([2, 6]) == 4.0\n"
)

TEST_FILES = {
    "test_c1.py": TEST_C1,
    "test_c2.py": TEST_C2,
    "test_c3.py": TEST_C3,
}

CALCS = {"c1": CALC_C1, "c2": CALC_C2, "c3": CALC_C3}

OVERLAPS = {
    "c1": ["test_c1.py::test_even", "test_c1.py::test_odd"],
    "c2": ["test_c2.py::test_exact"],
    "c3": ["test_c3.py::test_even_avg"],
}


@pytest.fixture(scope="module")
def median_scenario(tmp_path_factory):
    """Build the trees and run dirs, run the matrix once, share the document."""

    root = tmp_path_factory.mktemp("candidate-matrix-smoke")
    base = root / "base"
    base.mkdir()
    (base / "calc.py").write_text(CALC_BASE)
    # The union runs on the base too, so every test file must exist there.
    for name, source in TEST_FILES.items():
        (base / name).write_text(source)

    trees = {}
    run_dirs = {}
    for cid, calc_source in CALCS.items():
        tree = root / "tree-{}".format(cid)
        tree.mkdir()
        (tree / "calc.py").write_text(calc_source)
        for name, source in TEST_FILES.items():
            # The one deliberately-not-copied file: c3's tree never gets c2's
            # test file, so that id must come back "missing" there.
            if cid == "c3" and name == "test_c2.py":
                continue
            (tree / name).write_text(source)
        run_dir = root / "runs" / cid
        run_dir.mkdir(parents=True)
        (run_dir / "verifier_test.json").write_text(
            "[test] cmd: python3 -m pytest -q\n"
            + json.dumps({"replay": {"overlap": OVERLAPS[cid]}})
            + "\n"
        )
        trees[cid] = tree
        run_dirs[cid] = run_dir

    document = cm.build_from_run_dirs(
        str(base),
        {cid: (str(trees[cid]), str(run_dirs[cid])) for cid in sorted(CALCS)},
    )
    return {
        "doc": document,
        "trees": trees,
        "run_dirs": run_dirs,
        "base": base,
    }


def test_matrix_records_statuses_discrimination_and_missing(median_scenario):
    doc = median_scenario["doc"]
    matrix = doc["matrix"]
    # C1 (the correct fix) passes every test.
    for test_id in doc["tests"]:
        assert matrix[test_id]["c1"] == "passed", test_id
    # C2 (input special-casing) fails C1's and C3's general even-length tests.
    assert matrix["test_c1.py::test_even"]["c2"] == "failed"
    assert matrix["test_c3.py::test_even_avg"]["c2"] == "failed"
    # The odd-length test discriminates C3 (parity-breaking): it fails what the
    # base already got right.
    assert matrix["test_c1.py::test_odd"]["c3"] == "failed"
    assert "test_c1.py::test_odd" in doc["discriminating"]
    # The deliberately-not-copied file is a "missing" cell -- not a crash and
    # not a fabricated pass -- and it did not poison C3's other cells.
    assert matrix["test_c2.py::test_exact"]["c3"] == "missing"
    assert matrix["test_c1.py::test_even"]["c3"] == "passed"
    assert doc["distinguishability"] > 0
    # The base really is buggy for even lengths: the fail-to-pass anchor.
    assert "test_c1.py::test_even" in doc["base_failing"]


def test_rank_picks_the_correct_median_fix(median_scenario):
    scenario = median_scenario
    candidates = [
        select.load_candidate(str(scenario["run_dirs"][cid]), cid=cid)
        for cid in ("c1", "c2", "c3")
    ]
    result = select.rank(candidates, matrix=scenario["doc"]["matrix"])
    assert result["winner"] == "c1"
    assert result["ranked"][0]["id"] == "c1"


def test_syntax_error_tree_keeps_real_statuses_and_ranking(tmp_path):
    """A syntax-error file beside the valid files poisons neither the row nor rank.

    Kickoff: "add one tree containing a test file with a syntax error alongside
    the valid files: the other ids in that tree still get real statuses, and
    ``select.rank`` still picks the correct candidate."
    """

    base = tmp_path / "base"
    base.mkdir()
    (base / "calc.py").write_text(CALC_BASE)
    (base / "test_c1.py").write_text(TEST_C1)
    (base / "test_c2.py").write_text(TEST_C2)

    c1 = tmp_path / "tree-c1"
    c1.mkdir()
    (c1 / "calc.py").write_text(CALC_C1)
    (c1 / "test_c1.py").write_text(TEST_C1)
    (c1 / "test_c2.py").write_text(TEST_C2)

    c2 = tmp_path / "tree-c2"
    c2.mkdir()
    (c2 / "calc.py").write_text(CALC_C2)
    (c2 / "test_c1.py").write_text(TEST_C1)
    (c2 / "test_c2.py").write_text(TEST_C2)
    # The uncollectible file lives in c2's tree only.
    (c2 / "broken.py").write_text("def broken(:\n")

    overlaps = {
        "c1": ["test_c1.py::test_even", "test_c1.py::test_odd"],
        "c2": ["test_c2.py::test_exact", "broken.py::test_broken"],
    }
    run_dirs = {}
    for cid in ("c1", "c2"):
        run_dir = tmp_path / "runs" / cid
        run_dir.mkdir(parents=True)
        (run_dir / "verifier_test.json").write_text(
            json.dumps({"replay": {"overlap": overlaps[cid]}}) + "\n",
            encoding="utf-8",
        )
        run_dirs[cid] = run_dir

    document = cm.build_from_run_dirs(
        str(base),
        {cid: (str(tmp_path / f"tree-{cid}"), str(run_dirs[cid])) for cid in ("c1", "c2")},
    )

    matrix = document["matrix"]
    # The syntax-error file is an "error" cell -- not a crash, not a pass.
    assert matrix["broken.py::test_broken"]["c2"] == "error"
    # The valid files in the same tree keep their real statuses.
    assert matrix["test_c1.py::test_even"]["c2"] == "failed"
    assert matrix["test_c2.py::test_exact"]["c2"] == "passed"
    assert matrix["test_c1.py::test_even"]["c1"] == "passed"

    candidates = [
        select.load_candidate(str(run_dirs[cid]), cid=cid) for cid in ("c1", "c2")
    ]
    result = select.rank(candidates, matrix=matrix)
    assert result["winner"] == "c1"
    assert result["ranked"][0]["id"] == "c1"
