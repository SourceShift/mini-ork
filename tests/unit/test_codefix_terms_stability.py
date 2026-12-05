"""Repetition stability for ``codefix_terms._discrimination_slot`` (VF-K3).

A model-written check is only evidence when the same outcome repeats across
``MO_GENERATED_TEST_RUNS`` runs per side. These tests drive the slot through a
scripted duck-typed runner, so no pytest is spawned.
"""
from __future__ import annotations

import pytest

from mini_ork.certify import codefix_terms
from mini_ork.certify.verdict import REFUTED, UNVERIFIED
from mini_ork.runtime.engine import ExecOutcome

PATCH = (
    "diff --git a/calc.py b/calc.py\n"
    "--- a/calc.py\n"
    "+++ b/calc.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def double(x):\n"
    "-    return x\n"
    "+    return 2 * x\n"
)

POC = "import calc\n\n\ndef test_double():\n    assert calc.double(3) == 6\n"


def _outcome(status, *, test_defect=False):
    """An ExecOutcome; a flagged failure is a harness fact (broken probe)."""
    meta = {"test_defect": True} if test_defect else {}
    return ExecOutcome(status=status, meta=meta)


class ScriptedRunner:
    """Duck-typed runner: ``run_test(poc)`` walks the base script, a non-empty
    ``patch`` walks the candidate script. The last entry repeats if a script
    runs dry."""

    def __init__(self, base, candidate):
        self.base = list(base)
        self.candidate = list(candidate)
        self.base_statuses = []
        self.candidate_statuses = []

    def run_test(self, test_src, patch=""):
        if patch:
            i = min(len(self.candidate_statuses), len(self.candidate) - 1)
            self.candidate_statuses.append(self.candidate[i].status)
            return self.candidate[i]
        i = min(len(self.base_statuses), len(self.base) - 1)
        self.base_statuses.append(self.base[i].status)
        return self.base[i]


def test_knob_names_and_default():
    assert codefix_terms.GENERATED_TEST_RUNS_ENV == "MO_GENERATED_TEST_RUNS"
    assert codefix_terms.GENERATED_TEST_RUNS_DEFAULT == 3


def test_generated_test_runs_parsing(monkeypatch):
    monkeypatch.delenv("MO_GENERATED_TEST_RUNS", raising=False)
    assert codefix_terms.generated_test_runs() == 3
    assert codefix_terms.generated_test_runs({}) == 3
    assert codefix_terms.generated_test_runs(
        {"MO_GENERATED_TEST_RUNS": ""}) == 3
    assert codefix_terms.generated_test_runs(
        {"MO_GENERATED_TEST_RUNS": "5"}) == 5
    assert codefix_terms.generated_test_runs(
        {"MO_GENERATED_TEST_RUNS": "0"}) == 1
    assert codefix_terms.generated_test_runs(
        {"MO_GENERATED_TEST_RUNS": "99"}) == 10
    assert codefix_terms.generated_test_runs(
        {"MO_GENERATED_TEST_RUNS": "x"}) == 3
    assert codefix_terms.generated_test_runs(
        {"MO_GENERATED_TEST_RUNS": "1"}) == 1
    # environ=None reads os.environ, with the same clamp.
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "7")
    assert codefix_terms.generated_test_runs() == 7
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "0")
    assert codefix_terms.generated_test_runs() == 1


def test_stable_status():
    assert codefix_terms.stable_status(["failed", "failed", "failed"]) == "failed"
    assert codefix_terms.stable_status(["passed", "passed", "passed"]) == "passed"
    assert codefix_terms.stable_status(["passed"]) == "passed"
    assert codefix_terms.stable_status(["failed", "passed", "failed"]) is None
    assert codefix_terms.stable_status(["passed", "failed"]) is None
    assert codefix_terms.stable_status(["no_run", "no_run", "no_run"]) == "no_run"
    assert codefix_terms.stable_status([]) is None


def test_base_disagreement_is_unmeasured(monkeypatch):
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "3")
    runner = ScriptedRunner(
        base=[_outcome("failed"), _outcome("passed"), _outcome("failed")],
        candidate=[_outcome("passed")] * 3,
    )
    result = codefix_terms._discrimination_slot(POC, PATCH, runner)
    assert result == {
        "verdict": None,
        "state": "unmeasured",
        "reason": "check unstable on base",
        "base": "unstable",
        "base_statuses": ["failed", "passed", "failed"],
        "runs": 3,
    }
    # The unstable base returns before any candidate run.
    assert runner.candidate_statuses == []


def test_candidate_disagreement_is_not_refuted(monkeypatch):
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "3")
    runner = ScriptedRunner(
        base=[_outcome("failed")] * 3,
        candidate=[
            _outcome("passed"), _outcome("failed"), _outcome("passed"),
        ],
    )
    result = codefix_terms._discrimination_slot(POC, PATCH, runner)
    assert result["verdict"] is None
    assert result["verdict"] != REFUTED
    assert result["state"] == "unmeasured"
    assert result["reason"] == "check unstable on candidate"
    assert result["candidate"] == "unstable"
    assert result["candidate_statuses"] == ["passed", "failed", "passed"]
    assert result["base"] == "failed"
    assert result["runs"] == 3


def test_all_failed_on_candidate_refutes(monkeypatch):
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "3")
    runner = ScriptedRunner(
        base=[_outcome("failed")] * 3,
        candidate=[_outcome("failed")] * 3,
    )
    result = codefix_terms._discrimination_slot(POC, PATCH, runner)
    assert result == {
        "verdict": REFUTED,
        "reason": "the independent check still fails on the patch",
        "base": "failed",
        "candidate": "failed",
        "runs": 3,
    }


def test_all_passed_on_candidate_succeeds(monkeypatch):
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "3")
    runner = ScriptedRunner(
        base=[_outcome("failed")] * 3,
        candidate=[_outcome("passed")] * 3,
    )
    result = codefix_terms._discrimination_slot(POC, PATCH, runner)
    assert result == {
        "verdict": None,
        "reason": "check fails on base and passes on the patch",
        "base": "failed",
        "candidate": "passed",
        "runs": 3,
    }


def test_k1_reproduces_prior_output_plus_runs(monkeypatch):
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "1")
    refuted = codefix_terms._discrimination_slot(
        POC, PATCH,
        ScriptedRunner(base=[_outcome("failed")], candidate=[_outcome("failed")]),
    )
    assert refuted == {
        "verdict": REFUTED,
        "reason": "the independent check still fails on the patch",
        "base": "failed",
        "candidate": "failed",
        "runs": 1,
    }
    success = codefix_terms._discrimination_slot(
        POC, PATCH,
        ScriptedRunner(base=[_outcome("failed")], candidate=[_outcome("passed")]),
    )
    assert success == {
        "verdict": None,
        "reason": "check fails on base and passes on the patch",
        "base": "failed",
        "candidate": "passed",
        "runs": 1,
    }


def test_base_harness_fact_keeps_unmeasured(monkeypatch):
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "3")
    # A no_run mixed into real base runs is a harness fact, not instability.
    result = codefix_terms._discrimination_slot(
        POC, PATCH,
        ScriptedRunner(
            base=[_outcome("failed"), _outcome("no_run"), _outcome("failed")],
            candidate=[_outcome("passed")] * 3,
        ),
    )
    assert result["verdict"] is None
    assert result["state"] == "unmeasured"
    assert result["reason"] == "base run measured nothing"
    assert result["runs"] == 3
    # A broken probe among the base runs is the same harness fact.
    result = codefix_terms._discrimination_slot(
        POC, PATCH,
        ScriptedRunner(
            base=[
                _outcome("failed", test_defect=True),
                _outcome("failed"),
                _outcome("failed"),
            ],
            candidate=[_outcome("passed")] * 3,
        ),
    )
    assert result["verdict"] is None
    assert result["state"] == "unmeasured"
    assert result["reason"] == "base run measured nothing"
    assert result["runs"] == 3


def test_candidate_harness_fact_is_not_refuted(monkeypatch):
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "3")
    runner = ScriptedRunner(
        base=[_outcome("failed")] * 3,
        candidate=[
            _outcome("failed"),
            _outcome("failed", test_defect=True),
            _outcome("failed"),
        ],
    )
    result = codefix_terms._discrimination_slot(POC, PATCH, runner)
    assert result["verdict"] is None
    assert result["verdict"] != REFUTED
    assert result["state"] == "unmeasured"
    assert result["reason"] == "candidate failure is a harness fact"
    assert result["runs"] == 3


def test_base_passed_branches_need_all_k(monkeypatch):
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "3")
    # All k passed coherently → today's authoring fact (UNVERIFIED).
    result = codefix_terms._discrimination_slot(
        POC, PATCH,
        ScriptedRunner(base=[_outcome("passed")] * 3, candidate=[]),
    )
    assert result["verdict"] == UNVERIFIED
    assert result["reason"] == "check does not reproduce on base"
    assert result["base"] == "passed"
    assert result["runs"] == 3
    # A pass/fail mix is disagreement, not "does not reproduce".
    result = codefix_terms._discrimination_slot(
        POC, PATCH,
        ScriptedRunner(
            base=[_outcome("passed"), _outcome("passed"), _outcome("failed")],
            candidate=[],
        ),
    )
    assert result["verdict"] is None
    assert result["verdict"] != UNVERIFIED
    assert result["state"] == "unmeasured"
    assert result["reason"] == "check unstable on base"
    assert result["runs"] == 3


def test_candidate_nondisagreement_harness_status_is_unmeasured(monkeypatch):
    """An error on every candidate run is a stable harness status — still
    unmeasured, and never REFUTED."""
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "3")
    result = codefix_terms._discrimination_slot(
        POC, PATCH,
        ScriptedRunner(
            base=[_outcome("failed")] * 3,
            candidate=[_outcome("error")] * 3,
        ),
    )
    assert result["verdict"] is None
    assert result["state"] == "unmeasured"
    assert result["reason"] == "candidate run measured nothing"
    assert result["candidate"] == "error"
    assert result["runs"] == 3


@pytest.mark.parametrize("status", ["test_defect", "apply_fail", "no_run"])
def test_any_non_evidence_status_mixed_into_base_is_a_harness_fact(
        monkeypatch, status):
    monkeypatch.setenv("MO_GENERATED_TEST_RUNS", "2")
    result = codefix_terms._discrimination_slot(
        POC, PATCH,
        ScriptedRunner(
            base=[_outcome("failed"), _outcome(status)],
            candidate=[_outcome("passed")] * 2,
        ),
    )
    assert result["state"] == "unmeasured"
    assert result["reason"] == "base run measured nothing"
    assert result["runs"] == 2
