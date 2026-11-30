"""Calibration labels: confidence only where a judge scored it, first labels.

The 2026-11-29 verification panel measured two faults this file pins:

* the run-level rubric's agreement was stamped on every ``verifier_results``
  row, deterministic script verifiers included, so the column measured the
  judge rather than the verifier;
* nothing wrote ``is_false_positive`` / ``annotated_by``, so no confidence
  could ever be calibrated.

The fix is at the source: a ``verifier_ref`` node records NULL confidence
(Done When 1), and a post-publish verify that fails non-abstaining labels the
passes it contradicted (Done When 2–4). Every fixture builds its own SQLite
database and run directory under ``tmp_path`` — no network, no model, and no
``sys.path`` / ``sys.modules`` mutation at import time.
"""
from __future__ import annotations

import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from mini_ork.verify import levels, post_publish_flag

# The columns the real writers touch: ``verifier_result_record`` INSERTs the
# first seven, the calibration UPDATE targets the flag columns, and the rubric
# pair registers into verifier_rubrics / verifier_criteria.
_SCHEMA = """
CREATE TABLE verifier_results (
    result_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    verifier_name TEXT NOT NULL,
    rubric_id TEXT,
    verdict TEXT NOT NULL
        CHECK (verdict IN ('pass', 'fail', 'indeterminate', 'vacuous')),
    confidence REAL,
    scored_axes_json TEXT,
    is_false_positive INTEGER NOT NULL DEFAULT 0,
    is_false_negative INTEGER NOT NULL DEFAULT 0,
    annotated_by TEXT,
    annotated_at INTEGER,
    notes TEXT,
    created_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE verifier_rubrics (
    rubric_id TEXT PRIMARY KEY,
    name TEXT,
    description TEXT,
    task_class TEXT,
    axes_json TEXT,
    created_at INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE verifier_criteria (
    criterion_id TEXT PRIMARY KEY,
    rubric_id TEXT NOT NULL,
    axis_name TEXT NOT NULL,
    scale_hint TEXT,
    sort_order INTEGER,
    UNIQUE (rubric_id, axis_name)
);
CREATE TABLE task_runs (
    id TEXT PRIMARY KEY,
    status TEXT,
    verdict TEXT,
    notes TEXT,
    updated_at INTEGER
);
"""

# Two decisive items that split: 1 of 2 agrees with a 'pass' row, so the
# rubric's agreement with 'pass' is exactly 0.5.
RUBRIC_DOC = {
    "score": 0.5,
    "items": [
        {"label": "types", "verdict": "PASS", "note": "clean"},
        {"label": "errors", "verdict": "FAIL", "note": "none surfaced"},
    ],
}


def _make_db(tmp_path, name="state.db") -> str:
    db = str(tmp_path / name)
    con = sqlite3.connect(db)
    con.executescript(_SCHEMA)
    con.commit()
    con.close()
    return db


def _task_run(db, run_id, status="published", verdict="APPROVE") -> None:
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO task_runs (id, status, verdict) VALUES (?, ?, ?)",
        (run_id, status, verdict),
    )
    con.commit()
    con.close()


def _result(db, run_id, verifier_name, verdict="pass",
            is_false_negative=0) -> None:
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO verifier_results (result_id, run_id, verifier_name,"
        " verdict, is_false_negative, created_at) VALUES (?, ?, ?, ?, ?, 0)",
        (f"vr-{run_id}-{verifier_name}", run_id, verifier_name, verdict,
         is_false_negative),
    )
    con.commit()
    con.close()


def _rows(db, run_id) -> list[dict]:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT verifier_name, verdict, confidence, scored_axes_json,"
        " rubric_id, is_false_positive, is_false_negative, annotated_by,"
        " annotated_at FROM verifier_results WHERE run_id = ?"
        " ORDER BY verifier_name",
        (run_id,),
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]


def _failing(verifier="test", rc=1) -> dict:
    return {"verifier": verifier, "detail": "probe failure",
            "evidence_path": "", "rc": rc, "pass": False}


def _read_flag(run_dir) -> dict:
    with open(os.path.join(run_dir, post_publish_flag.FLAG_FILE),
              encoding="utf-8") as fh:
        return json.load(fh)


def _ctx(db, run_dir, verifier_ref) -> SimpleNamespace:
    return SimpleNamespace(
        db=db, run_id="vrun-1", run_dir=str(run_dir), run_dir_eff=str(run_dir),
        task_class="framework_edit", verifier_ref=verifier_ref,
    )


# ── Done When 1 ──────────────────────────────────────────────────────────────


def test_verifier_ref_confidence_is_null_but_canonical_keeps_agreement(tmp_path):
    """A deterministic node stores NULL; an LLM-judged node stores the rubric."""
    from mini_ork.cli.execute_handlers import _record_verifier_result

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "rubric.json").write_text(json.dumps(RUBRIC_DOC),
                                         encoding="utf-8")
    db = _make_db(tmp_path)

    _record_verifier_result(_ctx(db, run_dir, "verifiers/typecheck.py"), "pass")
    _record_verifier_result(_ctx(db, run_dir, ""), "pass")

    by_name = {r["verifier_name"]: r for r in _rows(db, "vrun-1")}
    assert set(by_name) == {"typecheck", "verifier@v1"}, sorted(by_name)

    # the deterministic verifier carries no invented rubric confidence ...
    assert by_name["typecheck"]["confidence"] is None, by_name["typecheck"]
    # ... while the canonical verifier keeps the measured agreement (1 of 2).
    assert by_name["verifier@v1"]["confidence"] == pytest.approx(0.5), \
        by_name["verifier@v1"]

    # rubric registration and persisted axes stay for BOTH rows
    items = RUBRIC_DOC["items"]
    for name in ("typecheck", "verifier@v1"):
        row = by_name[name]
        assert json.loads(row["scored_axes_json"]) == items, row
        assert row["rubric_id"], row
    con = sqlite3.connect(db)
    rubrics = con.execute("SELECT COUNT(*) FROM verifier_rubrics").fetchone()[0]
    criteria = con.execute(
        "SELECT COUNT(*) FROM verifier_criteria WHERE rubric_id = ?",
        (by_name["typecheck"]["rubric_id"],),
    ).fetchone()[0]
    con.close()
    assert rubrics == 2, rubrics
    assert criteria == len(items), criteria


# ── Done When 2 ──────────────────────────────────────────────────────────────


def test_contradicted_passes_are_labelled_and_hazard_pass_is_not(tmp_path, monkeypatch):
    monkeypatch.delenv("MO_REWARD_NON_BACKING_VERIFIERS", raising=False)
    db = _make_db(tmp_path)
    run_dir = str(tmp_path / "run")
    os.makedirs(run_dir)
    _task_run(db, "run-1")
    _result(db, "run-1", "test")
    _result(db, "run-1", "static-check")
    _result(db, "run-1", "security")
    _result(db, "run-1", "types", verdict="fail")

    rec = post_publish_flag.mark(
        db, "run-1", run_dir, "fail", trace_id="tr-1",
        failing=[_failing("test", rc=1)],
    )

    assert rec is not None, "a failing post-run verify must still escalate"
    assert rec["task_runs_verdict"] == "ESCALATE", rec
    assert rec.get("labelled") == 2, rec
    assert _read_flag(run_dir).get("labelled") == 2

    by = {r["verifier_name"]: r for r in _rows(db, "run-1")}
    for name in ("test", "static-check"):
        row = by[name]
        assert row["is_false_positive"] == 1, row
        assert row["annotated_by"] == "post_publish_flag", row
        assert isinstance(row["annotated_at"], int) and row["annotated_at"] > 0, row
    # a hazard scanner's pass is not contradicted by a failing test; a fail
    # row is not a pass row and is never labelled by this writer.
    assert by["security"]["is_false_positive"] == 0, by["security"]
    assert by["security"]["annotated_by"] is None, by["security"]
    assert by["types"]["is_false_positive"] == 0, by["types"]


# ── Done When 3 ──────────────────────────────────────────────────────────────


def test_abstaining_failure_escalates_but_labels_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("MO_REWARD_NON_BACKING_VERIFIERS", raising=False)
    db = _make_db(tmp_path)
    run_dir = str(tmp_path / "run")
    os.makedirs(run_dir)
    _task_run(db, "run-1")
    _result(db, "run-1", "test")
    _result(db, "run-1", "static-check")

    rec = post_publish_flag.mark(
        db, "run-1", run_dir, "fail", trace_id="tr-1",
        failing=[_failing("test", rc=levels.ABSTAIN_RC)],
    )

    assert rec is not None, "an abstaining failure still escalates as today"
    assert rec["task_runs_verdict"] == "ESCALATE", rec
    assert rec.get("labelled") == 0, rec
    for row in _rows(db, "run-1"):
        assert row["is_false_positive"] == 0, row
        assert row["annotated_by"] is None, row
        assert row["annotated_at"] is None, row


# ── Done When 4 ──────────────────────────────────────────────────────────────


def test_results_run_id_labels_that_run_not_the_task_run(tmp_path, monkeypatch):
    monkeypatch.delenv("MO_REWARD_NON_BACKING_VERIFIERS", raising=False)
    db = _make_db(tmp_path)
    run_dir = str(tmp_path / "run")
    os.makedirs(run_dir)
    _task_run(db, "task-run-1")
    for name in ("test", "static-check"):
        _result(db, "task-run-1", name)
        _result(db, "results-run-9", name)

    rec = post_publish_flag.mark(
        db, "task-run-1", run_dir, "fail", trace_id="tr-1",
        failing=[_failing("test", rc=1)],
        results_run_id="results-run-9",
    )

    assert rec is not None, rec
    assert rec.get("labelled") == 2, rec
    target = {r["verifier_name"]: r for r in _rows(db, "results-run-9")}
    other = {r["verifier_name"]: r for r in _rows(db, "task-run-1")}
    for name in ("test", "static-check"):
        assert target[name]["is_false_positive"] == 1, target[name]
        assert target[name]["annotated_by"] == "post_publish_flag", target[name]
        assert other[name]["is_false_positive"] == 0, other[name]
        assert other[name]["annotated_by"] is None, other[name]
