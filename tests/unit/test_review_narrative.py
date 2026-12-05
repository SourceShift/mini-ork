"""Unit tests for ``mini_ork/review/narrative.py`` (VF-K14)."""

from __future__ import annotations

import json

import pytest

from mini_ork.review import narrative

FACT_KEYS = (
    "files_changed", "touched_files", "worktree_path", "scope_violations",
    "skipped_steps", "status", "ready_for_tier1", "tests_added",
    "commands_run",
)


@pytest.fixture(autouse=True)
def _no_ambient_mode(monkeypatch):
    monkeypatch.delenv("MO_REVIEWER_NARRATIVE", raising=False)


def _summary(**overrides):
    base = {
        "files_changed": ["src/feature.py"],
        "touched_files": ["src/feature.py", "tests/unit/test_feature.py"],
        "worktree_path": "/worktrees/wt-feature",
        "scope_violations": [],
        "skipped_steps": [],
        "status": "completed",
        "ready_for_tier1": True,
        "tests_added": ["tests/unit/test_feature.py"],
        "commands_run": ["pytest -q tests/unit/test_feature.py"],
        "rationale": "I verified everything thoroughly; all edge cases are handled",
        "notes": "Internal note: the second pass was quick.",
        "confidence": 0.92,
    }
    base.update(overrides)
    return base


def test_constants():
    assert narrative.MODE_ENV == "MO_REVIEWER_NARRATIVE"
    assert narrative.MODE_FILE == "reviewer-inputs-mode.json"
    assert tuple(narrative.FACT_KEYS) == FACT_KEYS


@pytest.mark.parametrize("value", ["facts", "1", "on", "true", "FACTS", "True", "ON"])
def test_mode_truthy_values(value):
    assert narrative.mode({"MO_REVIEWER_NARRATIVE": value}) == "facts"


@pytest.mark.parametrize(
    "value", ["", "0", "off", "false", "no", "full", "maybe", "facts-only"]
)
def test_mode_non_truthy_values(value):
    assert narrative.mode({"MO_REVIEWER_NARRATIVE": value}) == "full"


def test_mode_unset_is_full():
    assert narrative.mode({}) == "full"


def test_facts_only_keeps_fact_keys_in_order():
    summary = _summary()
    out = narrative.facts_only(summary)

    assert set(out) == set(FACT_KEYS) | {"_redacted"}
    assert [key for key in out if key in FACT_KEYS] == list(FACT_KEYS)
    for key in FACT_KEYS:
        assert out[key] == summary[key]
    assert out["_redacted"] == ["confidence", "notes", "rationale"]


def test_facts_only_lists_dropped_keys_sorted():
    out = narrative.facts_only(
        {"zeta": 1, "rationale": "trust me", "alpha": 2, "status": "completed"}
    )
    assert out["_redacted"] == ["alpha", "rationale", "zeta"]
    assert out["status"] == "completed"


def test_render_summary_full_mode_is_none(tmp_path):
    path = tmp_path / "implementer-summary.json"
    path.write_text(json.dumps(_summary()), encoding="utf-8")
    assert narrative.render_summary(str(path), "full") is None


def test_render_summary_facts_mode_renders_indented_json(tmp_path):
    summary = _summary()
    path = tmp_path / "implementer-summary.json"
    path.write_text(json.dumps(summary), encoding="utf-8")

    text = narrative.render_summary(str(path), "facts")
    parsed = json.loads(text)
    expected = {key: summary[key] for key in FACT_KEYS}
    expected["_redacted"] = ["confidence", "notes", "rationale"]
    assert parsed == expected
    lines = text.splitlines()
    assert lines[1].startswith("  ") and not lines[1].startswith("   ")


def test_render_summary_falls_back_on_bad_input(tmp_path):
    assert narrative.render_summary(str(tmp_path / "missing.json"), "facts") is None

    broken = tmp_path / "broken.json"
    broken.write_text("{not valid json", encoding="utf-8")
    assert narrative.render_summary(str(broken), "facts") is None

    for index, payload in enumerate(("[1, 2, 3]", '"a string"', "42", "null")):
        path = tmp_path / f"payload-{index}.json"
        path.write_text(payload, encoding="utf-8")
        assert narrative.render_summary(str(path), "facts") is None


def test_record_mode_writes_the_mode_file(tmp_path):
    narrative.record_mode(str(tmp_path), "facts", ["confidence", "rationale"])
    data = json.loads((tmp_path / "reviewer-inputs-mode.json").read_text(encoding="utf-8"))
    assert data["mode"] == "facts"
    assert data["redacted"] == ["confidence", "rationale"]
    assert data["ts"] is not None


def test_record_mode_never_raises_on_unwritable_dir(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    narrative.record_mode(str(blocker / "run"), "facts", ["rationale"])


def test_facts_only_keeps_real_engine_summary_shape(tmp_path):
    """VF-K23: the REAL engine-normalised implementer-summary.json shape.

    The old fixture omitted ``touched_files`` / ``worktree_path``, so facts mode
    silently redacted them in a real run. Only the narrative pointer may go.
    """
    real_summary = {
        "status": "implemented",
        "worktree_path": "/worktrees/wt-run-x",
        "files_changed": ["mini_ork/review/narrative.py"],
        "implementation_log": "/runs/run-x/sessions/impl/narrative.md",
        "touched_files": ["mini_ork/review/narrative.py",
                          "tests/unit/test_review_narrative.py"],
        "ready_for_tier1": True,
    }

    facts = narrative.facts_only(real_summary)

    for key in ("status", "files_changed", "touched_files",
                "worktree_path", "ready_for_tier1"):
        assert facts[key] == real_summary[key]
    assert facts["_redacted"] == ["implementation_log"]

    path = tmp_path / "implementer-summary.json"
    path.write_text(json.dumps(real_summary), encoding="utf-8")
    rendered = json.loads(narrative.render_summary(str(path), "facts"))
    assert rendered["touched_files"] == real_summary["touched_files"]
    assert rendered["worktree_path"] == real_summary["worktree_path"]
    assert rendered["_redacted"] == ["implementation_log"]
