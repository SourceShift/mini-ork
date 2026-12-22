"""The code-fix prompts must ask for what the code-fix test verifier demands.

The verifier refuses a patch when no test fails on the old code. The implementer
prompt used to forbid writing tests, so a run that followed its instructions was
rejected: 13 of the 19 correct patches the replay benchmark did not accept
carried no test of their own.
"""
from __future__ import annotations

import re
from pathlib import Path

RECIPE = Path(__file__).resolve().parents[2] / "recipes" / "code-fix"


def _text(name: str) -> str:
    return re.sub(r"\s+", " ", (RECIPE / "prompts" / name).read_text(encoding="utf-8"))


def test_implementer_is_told_to_add_the_test_the_verifier_needs():
    text = _text("implementer.md")
    assert "A behaviour fix carries one regression test" in text
    assert "It must fail without your fix" in text
    assert "Do not weaken, skip or delete existing tests" in text


def test_implementer_is_no_longer_told_to_leave_tests_to_the_verifier():
    text = _text("implementer.md")
    assert "No inline tests" not in text
    assert "Write your own tests (verifier nodes handle that)" not in text


def test_planner_plans_the_regression_test():
    text = _text("planner.md")
    assert "Plan the regression test" in text
    assert "fails on the current code and passes with the fix" in text
