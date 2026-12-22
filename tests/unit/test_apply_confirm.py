"""``MO_APPLY_CONFIRM=1`` — a promotion has to survive a second, fresh scoring."""
from __future__ import annotations

import json

import pytest
from test_collapse_history_writer import (  # noqa: F401 — shared apply fixtures
    _attempts, _gate_summary, _seed_gradient, db, envscrub)

from mini_ork.cli import apply as ap

IDS = ["p1.md", "p2.md", "p3.md"]


def _scored(before: list[int], after: list[int]) -> dict:
    n = len(before)
    return {
        "before": sum(before) / n, "after": sum(after) / n, "n": n,
        "pertask_json": json.dumps({"before": before, "after": after, "ids": IDS[:n]}),
        "runs": [], "cost_usd": 0.1, "control_n": 1, "control_solved": before,
        "anchor_solved_frac": None, "directives": 1,
    }


GAIN = _scored([1, 0, 0], [1, 1, 0])


@pytest.fixture
def run_apply(db, tmp_path, capsys, monkeypatch):  # noqa: F811
    from mini_ork.learning import probe_scorer as ps
    _seed_gradient(db)
    target = tmp_path / "reviewer.md"
    target.write_text("ORIGINAL PROMPT\n")
    monkeypatch.setenv("MO_APPLY_SCORER", "probe")
    monkeypatch.setenv("MO_APPLY_ENABLED", "1")

    def go(*results):
        queue = list(results)

        def score(*_a, **_k):
            result = queue.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(ps, "probe_score", score)
        assert ap.apply_run("code_fix", "prompt_file", "prompts/reviewer.md",
                            str(target), db=db) == 0
        return (_gate_summary(capsys)["decision"], _attempts(db)[-1]["rationale"],
                len(queue), target.read_text() != "ORIGINAL PROMPT\n")

    return go


def test_off_by_default_one_scoring_promotes(run_apply):
    decision, rationale, unused, changed = run_apply(GAIN, GAIN)
    assert (decision, unused, changed) == ("promoted", 1, True)
    assert "confirm:" not in rationale


def test_a_gain_that_repeats_is_promoted(run_apply, monkeypatch):
    monkeypatch.setenv("MO_APPLY_CONFIRM", "1")
    decision, rationale, unused, changed = run_apply(
        GAIN, _scored([1, 0, 0], [1, 0, 1]))
    assert (decision, unused, changed) == ("promoted", 0, True)
    assert "confirm: repeated" in rationale and "flipped=2/3" in rationale


@pytest.mark.parametrize("second", [
    _scored([1, 0, 0], [1, 0, 0]),                      # the gain is gone
    _scored([1, 0, 0], [0, 1, 1]),                      # higher, but breaks a task
    {"n": 0, "before": 0.0, "after": 0.0},              # budget ran out
    None,
    RuntimeError("no lane"),
])
def test_a_gain_that_does_not_repeat_is_quarantined(run_apply, monkeypatch, second):
    monkeypatch.setenv("MO_APPLY_CONFIRM", "1")
    decision, rationale, _unused, changed = run_apply(GAIN, second)
    assert (decision, changed) == ("quarantined", False)
    assert "confirm: NOT repeated" in rationale


def test_a_rejected_candidate_does_not_pay_for_a_second_run(run_apply, monkeypatch):
    monkeypatch.setenv("MO_APPLY_CONFIRM", "1")
    decision, _r, unused, _c = run_apply(_scored([1, 0, 0], [1, 0, 0]), GAIN)
    assert (decision, unused) == ("quarantined", 1)
