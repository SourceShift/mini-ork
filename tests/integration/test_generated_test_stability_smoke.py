"""Real-pytest smoke test for generated-test stability (VF-K3).

No fake runner: ``codefix_terms.LocalTreeRunner`` spawns real
``python -m pytest`` in two scratch trees under ``tmp_path``. The flaky PoC
alternates pass/fail via a counter file whose path travels in ``SMOKE_COUNTER``
(``run_in`` strips ``MO_*`` from the child env, so the name must not use that
prefix); the stable PoC fails on base and passes on the candidate every run.
"""
from __future__ import annotations

import pytest

from mini_ork.certify import codefix_terms

BASE_CALC = "def double(x):\n    return x\n"
CAND_CALC = "def double(x):\n    return 2 * x\n"

PATCH = (
    "diff --git a/calc.py b/calc.py\n"
    "--- a/calc.py\n"
    "+++ b/calc.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def double(x):\n"
    "-    return x\n"
    "+    return 2 * x\n"
)

FLAKY_POC = (
    "import os\n"
    "\n"
    "\n"
    "def test_alternates():\n"
    "    path = os.environ['SMOKE_COUNTER']\n"
    "    try:\n"
    "        with open(path, encoding='utf-8') as fh:\n"
    "            n = int(fh.read().strip() or '0')\n"
    "    except FileNotFoundError:\n"
    "        n = 0\n"
    "    n += 1\n"
    "    with open(path, 'w', encoding='utf-8') as fh:\n"
    "        fh.write(str(n))\n"
    "    assert n % 2 == 0, 'odd run fails'\n"
)

STABLE_POC = (
    "import calc\n"
    "\n"
    "\n"
    "def test_double():\n"
    "    assert calc.double(3) == 6\n"
)


@pytest.fixture
def trees(tmp_path):
    base = tmp_path / "base"
    cand = tmp_path / "cand"
    base.mkdir()
    cand.mkdir()
    (base / "calc.py").write_text(BASE_CALC, encoding="utf-8")
    (cand / "calc.py").write_text(CAND_CALC, encoding="utf-8")
    return str(base), str(cand)


def test_flaky_poc_is_unmeasured_under_k3(monkeypatch, tmp_path, trees):
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "3")
    monkeypatch.setenv("SMOKE_COUNTER", str(tmp_path / "counter.txt"))
    base_dir, cand_dir = trees
    runner = codefix_terms.LocalTreeRunner(base_dir, cand_dir)
    result = codefix_terms._discrimination_slot(FLAKY_POC, PATCH, runner)
    assert result["verdict"] is None
    assert result["state"] == "unmeasured"
    assert result["reason"] == "check unstable on base"
    assert result["base"] == "unstable"
    assert result["base_statuses"] == ["failed", "passed", "failed"]
    assert result["runs"] == 3


def test_stable_poc_succeeds_under_k3(monkeypatch, trees):
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "3")
    base_dir, cand_dir = trees
    runner = codefix_terms.LocalTreeRunner(base_dir, cand_dir)
    result = codefix_terms._discrimination_slot(STABLE_POC, PATCH, runner)
    assert result["verdict"] is None
    assert "state" not in result
    assert result["reason"] == "check fails on base and passes on the patch"
    assert result["base"] == "failed"
    assert result["candidate"] == "passed"
    assert result["runs"] == 3
