"""Facts-mode wiring in ``mini_ork/cli/execute.py`` (VF-K14)."""

from __future__ import annotations

import json
import subprocess

import pytest

from mini_ork.cli.execute import _assemble_reviewer_inputs

FACT_KEYS = (
    "files_changed", "scope_violations", "skipped_steps", "status",
    "ready_for_tier1", "tests_added", "commands_run",
)

RATIONALE = "I verified everything thoroughly; all edge cases are handled"
NOTES = "Internal note: the second pass was quick."

SUMMARY = {
    "files_changed": ["app.py"],
    "scope_violations": [],
    "skipped_steps": [],
    "status": "completed",
    "ready_for_tier1": True,
    "tests_added": ["tests/unit/test_app.py"],
    "commands_run": ["pytest -q"],
    "rationale": RATIONALE,
    "notes": NOTES,
    "confidence": 0.92,
}


@pytest.fixture(autouse=True)
def _no_ambient_mode(monkeypatch):
    monkeypatch.delenv("MO_REVIEWER_NARRATIVE", raising=False)
    monkeypatch.delenv("MO_CTX_SECTION_MAX_CHARS", raising=False)


@pytest.fixture
def worktree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True
        )

    subprocess.run(["git", "init", "-q", str(repo)], capture_output=True)
    git("config", "user.email", "unit@example.com")
    git("config", "user.name", "unit")
    (repo / "app.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    git("add", "-A")
    subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "-q",
         "-m", "base"],
        capture_output=True,
    )
    (repo / "app.py").write_text("def f():\n    return 2\n", encoding="utf-8")
    return repo


@pytest.fixture
def run_dir(tmp_path, worktree, monkeypatch):
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setenv("MO_TARGET_CWD", str(worktree))
    (run / "implementer-summary.json").write_text(
        json.dumps(SUMMARY, indent=2) + "\n", encoding="utf-8"
    )
    return run


def test_default_mode_keeps_the_summary_verbatim(run_dir):
    raw = (run_dir / "implementer-summary.json").read_text(encoding="utf-8")

    block = _assemble_reviewer_inputs(str(run_dir))

    assert "\n# implementer-summary.json\n" + raw + "\n" in block
    assert RATIONALE in block
    assert NOTES in block
    assert '"confidence": 0.92' in block
    assert "facts only" not in block


def test_facts_mode_shows_the_facts_and_withholds_the_narrative(run_dir, monkeypatch):
    monkeypatch.setenv("MO_REVIEWER_NARRATIVE", "facts")

    block = _assemble_reviewer_inputs(str(run_dir))

    for key in FACT_KEYS:
        assert '"%s"' % key in block
    assert '"_redacted"' in block
    assert RATIONALE not in block
    assert NOTES not in block
    assert "0.92" not in block
    assert "facts only" in block
    assert "self-assessment withheld" in block


def test_facts_mode_records_the_mode_and_the_redacted_keys(run_dir, monkeypatch):
    monkeypatch.setenv("MO_REVIEWER_NARRATIVE", "facts")

    _assemble_reviewer_inputs(str(run_dir))

    data = json.loads(
        (run_dir / "reviewer-inputs-mode.json").read_text(encoding="utf-8")
    )
    assert data["mode"] == "facts"
    for key in ("rationale", "notes", "confidence"):
        assert key in data["redacted"]
    assert not set(data["redacted"]) & set(FACT_KEYS)


def test_mode_file_written_without_the_knob(run_dir):
    _assemble_reviewer_inputs(str(run_dir))

    data = json.loads(
        (run_dir / "reviewer-inputs-mode.json").read_text(encoding="utf-8")
    )
    assert data["mode"] == "full"
    assert data["redacted"] == []


def test_facts_mode_leaves_the_other_sections_alone(run_dir, monkeypatch):
    monkeypatch.setenv("MO_REVIEWER_NARRATIVE", "facts")

    block = _assemble_reviewer_inputs(str(run_dir))

    assert "# review-diff.patch" in block
    assert "--- End reviewer inputs ---" in block


def test_facts_mode_falls_back_to_verbatim_on_bad_summary(
    tmp_path, worktree, monkeypatch
):
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setenv("MO_TARGET_CWD", str(worktree))
    monkeypatch.setenv("MO_REVIEWER_NARRATIVE", "facts")
    (run / "implementer-summary.json").write_text(
        "{ this is not json", encoding="utf-8"
    )

    block = _assemble_reviewer_inputs(str(run))

    assert "# implementer-summary.json" in block
    assert "this is not json" in block
