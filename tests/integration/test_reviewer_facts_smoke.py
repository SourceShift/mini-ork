"""Model-free smoke: the facts mode across a realistic reviewer-inputs run (VF-K14)."""

from __future__ import annotations

import json
import subprocess

import pytest

from mini_ork.cli.execute import _assemble_reviewer_inputs

PERSUASIVE = "I verified everything thoroughly; all edge cases are handled"

SUMMARY = {
    "files_changed": ["src/feature.py"],
    "scope_violations": [],
    "skipped_steps": [],
    "status": "completed",
    "ready_for_tier1": True,
    "tests_added": ["tests/unit/test_feature.py"],
    "commands_run": ["pytest -q tests/unit/test_feature.py"],
    "rationale": PERSUASIVE,
    "notes": "Internal note: the second pass was quick.",
    "confidence": 0.92,
}

VERIFIER = {"status": "pass", "suite_green": True, "summary": "12 passed"}


@pytest.fixture(autouse=True)
def _no_ambient_mode(monkeypatch):
    monkeypatch.delenv("MO_REVIEWER_NARRATIVE", raising=False)
    monkeypatch.delenv("MO_CTX_SECTION_MAX_CHARS", raising=False)


@pytest.fixture
def smoke_run(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    run = tmp_path / "run"
    run.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True
        )

    subprocess.run(["git", "init", "-q", str(repo)], capture_output=True)
    git("config", "user.email", "smoke@example.com")
    git("config", "user.name", "smoke")
    (repo / "src" / "feature.py").write_text(
        "def f():\n    return 1\n", encoding="utf-8"
    )
    git("add", "-A")
    subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "-q",
         "-m", "base"],
        capture_output=True,
    )
    (repo / "src" / "feature.py").write_text(
        "def f():\n    return 2\n", encoding="utf-8"
    )

    monkeypatch.setenv("MO_TARGET_CWD", str(repo))
    (run / "implementer-summary.json").write_text(
        json.dumps(SUMMARY, indent=2) + "\n", encoding="utf-8"
    )
    (run / "verifier_test.json").write_text(
        json.dumps(VERIFIER, indent=2) + "\n", encoding="utf-8"
    )
    (run / "review-diff.patch").write_text(
        "--- a/src/feature.py\n+++ b/src/feature.py\n@@ -1,2 +1,2 @@\n"
        " def f():\n-    return 1\n+    return 2\n",
        encoding="utf-8",
    )
    return run


def test_persuasive_rationale_reaches_the_prompt_only_in_full_mode(
    smoke_run, monkeypatch
):
    full_block = _assemble_reviewer_inputs(str(smoke_run))

    monkeypatch.setenv("MO_REVIEWER_NARRATIVE", "facts")
    facts_block = _assemble_reviewer_inputs(str(smoke_run))

    assert PERSUASIVE in full_block
    assert PERSUASIVE not in facts_block


def test_the_facts_reach_the_prompt_in_both_modes(smoke_run, monkeypatch):
    full_block = _assemble_reviewer_inputs(str(smoke_run))

    monkeypatch.setenv("MO_REVIEWER_NARRATIVE", "facts")
    facts_block = _assemble_reviewer_inputs(str(smoke_run))

    for block in (full_block, facts_block):
        assert "src/feature.py" in block
        assert '"status": "completed"' in block
        assert "# verifier_test.json" in block
        assert "# review-diff.patch" in block


def test_the_facts_only_marker_appears_only_in_facts_mode(smoke_run, monkeypatch):
    full_block = _assemble_reviewer_inputs(str(smoke_run))

    monkeypatch.setenv("MO_REVIEWER_NARRATIVE", "facts")
    facts_block = _assemble_reviewer_inputs(str(smoke_run))

    assert "facts only" not in full_block
    assert "facts only" in facts_block
    assert "self-assessment withheld" in facts_block
