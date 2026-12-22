"""An implementer can stop at a real wall instead of faking a result."""
from __future__ import annotations

import os
import sqlite3
import time
from types import SimpleNamespace

import pytest
import test_revise_loop as loop

from mini_ork.cli import execute as ex
from mini_ork.cli import execute_handlers as exh

REPORT = "The API key for the billing service does not exist\n\n$ env | grep BILLING\n(no output)\n"

_isolate = loop._isolate_run_environment


def _write(run_dir, text=REPORT, age: float = 0.0):
    path = run_dir / "blocked-implementer.md"
    path.write_text(text)
    if age:
        os.utime(path, (time.time() - age,) * 2)


def test_the_reason_is_the_first_line(tmp_path):
    start = time.time()
    _write(tmp_path)
    assert exh.read_blocked_report(str(tmp_path), "implementer", start) == (
        "The API key for the billing service does not exist")


@pytest.mark.parametrize("text, age, since_offset", [
    ("This is too hard", 0, 0),        # a claim with no evidence
    ("", 0, 0),
    (REPORT, 60, 0),                   # left by an earlier attempt
])
def test_what_does_not_count_as_a_report(tmp_path, text, age, since_offset):
    start = time.time() - since_offset
    _write(tmp_path, text, age)
    assert exh.read_blocked_report(str(tmp_path), "implementer", start) is None


def test_one_implementer_cannot_stop_another(tmp_path):
    start = time.time()
    _write(tmp_path)
    assert exh.read_blocked_report(str(tmp_path), "other_implementer", start) is None


def test_no_dispatch_marker_means_no_report(tmp_path):
    _write(tmp_path)
    assert exh.read_blocked_report(str(tmp_path), "implementer", None) is None


def test_the_switch_removes_the_offer_and_the_exit(tmp_path, monkeypatch):
    _write(tmp_path)
    assert "blocked-implementer.md" in exh.blocked_exit_block(str(tmp_path), "implementer")
    monkeypatch.setenv("MO_BLOCKED_EXIT", "0")
    assert exh.blocked_exit_block(str(tmp_path), "implementer") == ""
    assert exh.read_blocked_report(str(tmp_path), "implementer", time.time()) is None


def test_stopping_honestly_is_not_scored_against_the_lane():
    assert ex.is_non_learnable_exit("impl_blocked")


def _run_with_report(tmp_path, monkeypatch, text):
    real_main = ex.main

    def main(argv, root, dispatch_fn):
        def dispatch(task_class, lane, prompt):
            if "Implement:" in prompt and text:
                assert "blocked-implementer.md" in prompt
                _write(tmp_path / "run", text)
            return dispatch_fn(task_class, lane, prompt)
        return real_main(argv=argv, root=root, dispatch_fn=dispatch)

    monkeypatch.setattr(ex, "main", main)
    return loop._run(tmp_path, monkeypatch, workflow=loop._base_workflow(),
                     reviewer_verdicts=["needs_revision", "pass"])


def test_a_blocked_run_pays_for_nothing_after_the_implementer(tmp_path, monkeypatch):
    rc, state, run_dir = _run_with_report(tmp_path, monkeypatch, REPORT)
    assert rc != 0
    assert (state["implementer"], state["reviewer"]) == (1, 0)
    assert not (run_dir / ".revise-test-count").exists()
    con = sqlite3.connect(tmp_path / "db" / ".mini-ork" / "state.db")
    (notes,) = con.execute("SELECT notes FROM task_runs WHERE id = 'r'").fetchone()
    con.close()
    assert "impl_blocked: The API key for the billing service" in notes


def test_a_bare_claim_is_judged_like_any_other_attempt(tmp_path, monkeypatch):
    _rc, state, _run_dir = _run_with_report(tmp_path, monkeypatch, "Too hard.")
    assert (state["implementer"], state["reviewer"]) == (2, 2)


def test_the_minimal_scaffold_can_stop_too(tmp_path, monkeypatch):
    from mini_ork.agent import minimal

    def run_minimal(prompt, cwd):
        assert "blocked-implementer.md" in prompt
        _write(tmp_path / "run")
        return SimpleNamespace(final_output="I stopped.")

    monkeypatch.setattr(minimal, "run_minimal", run_minimal)
    monkeypatch.setenv("MO_NODE_SCAFFOLD", "minimal")
    rc, state, run_dir = loop._run(tmp_path, monkeypatch, workflow=loop._base_workflow(),
                                   reviewer_verdicts=["pass"])
    assert rc != 0
    assert (state["implementer"], state["reviewer"]) == (0, 0)
    assert (run_dir / "impl-implementer.log").read_text() == "I stopped."
    assert not list(run_dir.glob(".dispatch-marker-*"))
