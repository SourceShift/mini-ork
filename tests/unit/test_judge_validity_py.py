"""Unit tests for ``mini_ork.gates.judge_validity`` and its promotion guard.

Kickoff G10-T03: measure each judge lane's approvals against
execution-grounded ``verifier_results`` evidence, emit a per-lane agreement
envelope, and quarantine a promotion when a measured lane falls below the
agreement floor.

The fixtures build real temp SQLite history DBs with the production column
names (``execution_traces(run_id, agent_version_id, reviewer_verdict)`` and
``verifier_results(run_id, verdict, is_false_positive)``) so a schema drift
fails here rather than silently degrading to "no history" in production.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid

import pytest

from mini_ork.gates import judge_validity
from mini_ork.gates.promotion_gate import promotion_evaluate

HISTORY_DDL = """
CREATE TABLE IF NOT EXISTS execution_traces (
    trace_id            TEXT PRIMARY KEY,
    run_id              TEXT,
    task_class          TEXT,
    reviewer_verdict    TEXT,
    verifier_output     TEXT,
    status              TEXT,
    agent_version_id    TEXT,
    workflow_version_id TEXT,
    created_at          INTEGER
);
CREATE TABLE IF NOT EXISTS verifier_results (
    result_id          TEXT PRIMARY KEY,
    run_id             TEXT NOT NULL,
    verifier_name      TEXT,
    verdict            TEXT NOT NULL,
    is_false_positive  INTEGER NOT NULL DEFAULT 0,
    created_at         INTEGER
);
"""

GATE_DDL = """
CREATE TABLE IF NOT EXISTS promotion_records (
    promotion_id        TEXT PRIMARY KEY,
    candidate_id        TEXT NOT NULL,
    from_version_id     TEXT NOT NULL,
    to_version_id       TEXT NOT NULL,
    decision            TEXT NOT NULL CHECK(decision IN (
                            'promoted','quarantined','rejected',
                            'pending_human_approval')),
    rationale           TEXT,
    utility_before      REAL,
    utility_after       REAL,
    benchmark_run_id    TEXT,
    decided_by          TEXT NOT NULL DEFAULT 'gate',
    decided_at          TEXT
);
CREATE TABLE IF NOT EXISTS workflow_candidates (
    candidate_id             TEXT PRIMARY KEY,
    base_workflow_version_id TEXT
);
CREATE TABLE IF NOT EXISTS benchmark_results (
    benchmark_id   TEXT,
    candidate_id   TEXT,
    run_id         TEXT,
    pass           INTEGER,
    utility_score  REAL
);
"""

LEGACY_RESULT_KEYS = {
    "decision", "rationale", "utility_before", "utility_after",
    "utility_delta", "benchmark_run_id", "n_runs", "all_pass",
    "safety_violations", "verifier_audit",
}


# ── history fixtures ────────────────────────────────────────────────────────


def _history_db(tmp_path, name="history.db"):
    path = tmp_path / name
    con = sqlite3.connect(str(path))
    con.executescript(HISTORY_DDL)
    con.commit()
    con.close()
    return str(path)


def _populate(db_path, rows):
    """rows: ``(agent_version_id, reviewer_verdict, verifier_rows)``.

    ``verifier_rows`` is a list of ``(verdict, is_false_positive)`` pairs; an
    empty list is the kickoff's "no rows -> skip the run (unmeasured)" case.
    """
    con = sqlite3.connect(db_path)
    con.executescript(HISTORY_DDL)
    for idx, (av, verdict, verifier_rows) in enumerate(rows):
        run_id = f"run-{idx:05d}"
        con.execute(
            "INSERT INTO execution_traces (trace_id, run_id, reviewer_verdict,"
            " agent_version_id, created_at) VALUES (?,?,?,?,?)",
            (f"trace-{idx:05d}", run_id, verdict, av, idx),
        )
        for j, (v, fp) in enumerate(verifier_rows):
            con.execute(
                "INSERT INTO verifier_results (result_id, run_id, verdict,"
                " is_false_positive, created_at) VALUES (?,?,?,?,?)",
                (f"vr-{idx:05d}-{j}", run_id, v, fp, idx),
            )
    con.commit()
    con.close()


def _good_db(tmp_path):
    db = _history_db(tmp_path, name="good.db")
    _populate(db, [("claude-opus-4", "approve", [("pass", 0)])] * 30)
    return db


def _bad_db(tmp_path):
    db = _history_db(tmp_path, name="bad.db")
    rows = [("glm-4.7", "reject", [("fail", 0)])] * 18
    rows += [("glm-4.7", "approve", [("fail", 0)])] * 12
    _populate(db, rows)
    return db


# ── (1) wilson_lower ────────────────────────────────────────────────────────


def test_wilson_lower_n_zero_is_zero():
    assert judge_validity.wilson_lower(0, 0) == 0.0


def test_wilson_lower_no_successes_is_zero():
    assert judge_validity.wilson_lower(0, 10) == 0.0


def test_wilson_lower_all_successes_below_one_above_floor():
    lower = judge_validity.wilson_lower(30, 30)
    assert 0.8 < lower < 1.0


def test_wilson_lower_monotone_in_successes():
    values = [judge_validity.wilson_lower(k, 30) for k in range(31)]
    assert values == sorted(values)
    assert values[10] < values[20]


def test_wilson_lower_monotone_in_n_at_fixed_proportion():
    # p-hat = 0.6 at n = 10, 30, 50: more evidence, tighter interval.
    assert (
        judge_validity.wilson_lower(6, 10)
        < judge_validity.wilson_lower(18, 30)
        < judge_validity.wilson_lower(30, 50)
    )


def test_wilson_lower_smaller_z_narrows_interval():
    assert judge_validity.wilson_lower(30, 30, z=1.0) > (
        judge_validity.wilson_lower(30, 30)
    )


# ── (2) agreement ───────────────────────────────────────────────────────────


def test_agreement_below_overlap_is_unmeasured_and_admits():
    out = judge_validity.agreement([(True, True)] * 5)
    assert out["measured"] is False
    assert out["n"] == 5
    assert out["accuracy"] is None
    assert out["false_approve"] is None
    assert out["false_reject"] is None
    assert out["accuracy_lower"] is None
    assert out["admit"] is True
    assert out["reason"] == "insufficient overlap (n=5)"


def test_agreement_zero_rows_admits():
    out = judge_validity.agreement([])
    assert out["measured"] is False
    assert out["admit"] is True
    assert out["reason"] == "insufficient overlap (n=0)"


def test_agreement_overlap_boundary_is_inclusive():
    assert judge_validity.agreement([(True, True)] * 29)["measured"] is False
    assert judge_validity.agreement([(True, True)] * 30)["measured"] is True


def test_agreement_all_agree_uses_wilson_lower():
    out = judge_validity.agreement([(True, True)] * 30)
    assert out["measured"] is True
    assert out["accuracy"] == pytest.approx(1.0)
    assert out["false_approve"] == pytest.approx(0.0)
    assert out["false_reject"] == pytest.approx(0.0)
    assert out["accuracy_lower"] == pytest.approx(
        judge_validity.wilson_lower(30, 30)
    )
    assert out["admit"] is True


def test_agreement_point_six_accuracy_rejects():
    rows = [(True, True)] * 18 + [(True, False)] * 12
    out = judge_validity.agreement(rows)
    assert out["measured"] is True
    assert out["accuracy"] == pytest.approx(0.6)
    assert out["false_approve"] == pytest.approx(0.4)
    assert out["false_reject"] == pytest.approx(0.0)
    assert out["accuracy_lower"] == pytest.approx(
        judge_validity.wilson_lower(18, 30)
    )
    assert out["admit"] is False
    assert any(ch.isdigit() for ch in out["reason"])


def test_agreement_min_overlap_kwarg():
    out = judge_validity.agreement([(True, True)] * 5, min_overlap=5)
    assert out["measured"] is True
    assert out["min_overlap"] == 5
    assert out["accuracy"] == pytest.approx(1.0)


def test_agreement_min_env_is_tighten_only(monkeypatch):
    rows = [(True, True)] * 21 + [(True, False)] * 9
    monkeypatch.delenv("MO_JUDGE_VALIDITY_MIN", raising=False)
    assert judge_validity.agreement(rows)["admit"] is False
    # A lower env value must be clamped UP to the 0.80 default, never honored.
    monkeypatch.setenv("MO_JUDGE_VALIDITY_MIN", "0.5")
    assert judge_validity.agreement(rows)["admit"] is False


def test_agreement_min_env_can_tighten(monkeypatch):
    rows = [(True, True)] * 30
    monkeypatch.delenv("MO_JUDGE_VALIDITY_MIN", raising=False)
    assert judge_validity.agreement(rows)["admit"] is True
    monkeypatch.setenv("MO_JUDGE_VALIDITY_MIN", "0.99")
    assert judge_validity.agreement(rows)["admit"] is False


# ── (3) audit ───────────────────────────────────────────────────────────────


def test_audit_judge_and_execution_agree(tmp_path):
    db = _history_db(tmp_path)
    _populate(db, [("claude-opus-4", "approve", [("pass", 0)])] * 30)
    out = judge_validity.audit(db)
    assert out["rows"] == 30
    assert out["admit"] is True
    assert out["lanes"]["opus"]["n"] == 30
    assert out["lanes"]["opus"]["accuracy"] == pytest.approx(1.0)
    assert isinstance(out["audited_at"], int)


def test_audit_execution_side_is_independent_of_judge_side(tmp_path):
    # The judge approved ALL 30 runs; only ``verifier_results`` says half of
    # them failed. If the execution side came from reviewer_verdict, accuracy
    # would be 1.0.
    db = _history_db(tmp_path)
    rows = []
    for i in range(30):
        verdicts = [("pass", 0)] if i < 15 else [("fail", 0)]
        rows.append(("glm-4.7", "approve", verdicts))
    _populate(db, rows)
    out = judge_validity.audit(db)
    lane = out["lanes"]["glm"]
    assert lane["n"] == 30
    assert lane["accuracy"] == pytest.approx(0.5)
    assert lane["false_approve"] == pytest.approx(0.5)
    assert lane["false_reject"] == pytest.approx(0.0)
    assert out["admit"] is False


def test_audit_false_reject_is_reject_plus_pass(tmp_path):
    db = _history_db(tmp_path)
    rows = [("kimi-k2", "reject", [("pass", 0)])] * 2
    rows += [("kimi-k2", "reject", [("fail", 0)])] * 28
    _populate(db, rows)
    lane = judge_validity.audit(db)["lanes"]["kimi"]
    assert lane["accuracy"] == pytest.approx(28 / 30)
    assert lane["false_reject"] == pytest.approx(2 / 30)
    assert lane["false_approve"] == pytest.approx(0.0)


def test_audit_pass_requires_genuine_unflagged_pass(tmp_path):
    # Updated for the 2026-11-30 re-audit rule: an execution pass requires
    # *all* backing verifiers to pass. The third run has both a ``fail`` and a
    # ``pass``, so it is an execution failure even though one verifier passed
    # (previously "any pass wins" scored it as a pass).
    db = _history_db(tmp_path)
    _populate(db, [
        ("deepseek-v3", "approve", [("pass", 0)]),
        ("deepseek-v3", "approve", [("pass", 1)]),  # flagged: not a pass
        ("deepseek-v3", "approve", [("fail", 0), ("pass", 0)]),  # fail wins
    ])
    lane = judge_validity.audit(db)["lanes"]["deepseek"]
    assert lane["n"] == 3
    assert lane["accuracy"] == pytest.approx(1 / 3)
    assert lane["false_approve"] == pytest.approx(2 / 3)


def test_audit_skips_unknown_verdicts_and_unmeasured_runs(tmp_path):
    db = _history_db(tmp_path)
    rows = [("opus-4", "approve", [("pass", 0)])] * 30
    rows.append(("opus-4", None, [("pass", 0)]))
    rows.append(("opus-4", "", [("pass", 0)]))
    rows.append(("opus-4", "sideways", [("pass", 0)]))
    rows.append(("opus-4", "approve", []))  # no verifier evidence
    _populate(db, rows)
    out = judge_validity.audit(db)
    assert out["rows"] == 30
    assert out["lanes"]["opus"]["n"] == 30


def test_audit_lane_family_tokens(tmp_path):
    db = _history_db(tmp_path)
    _populate(db, [
        ("claude-opus-4-20250115", "approve", [("pass", 0)]),
        ("glm-4.7", "approve", [("pass", 0)]),
        ("minimax-m2", "approve", [("pass", 0)]),
        ("deepseek-v3", "approve", [("pass", 0)]),
        ("kimi-k2", "approve", [("pass", 0)]),
        ("codex-1", "approve", [("pass", 0)]),
        ("mystery-model-v1", "approve", [("pass", 0)]),
        ("Opus-4-mixed-case", "approve", [("pass", 0)]),
    ])
    lanes = judge_validity.audit(db)["lanes"]
    assert set(lanes) == {
        "opus", "glm", "minimax", "deepseek", "kimi", "codex", "_unknown",
    }
    assert lanes["opus"]["n"] == 2


def test_audit_weak_lane_is_not_masked_by_strong_lane(tmp_path):
    db = _history_db(tmp_path)
    rows = [("claude-opus-4", "approve", [("pass", 0)])] * 30
    rows += [("glm-4.7", "reject", [("fail", 0)])] * 18
    rows += [("glm-4.7", "approve", [("fail", 0)])] * 12
    _populate(db, rows)
    out = judge_validity.audit(db)
    assert out["lanes"]["opus"]["admit"] is True
    assert out["lanes"]["glm"]["admit"] is False
    assert out["admit"] is False
    assert "glm" in out["reason"]
    assert any(ch.isdigit() for ch in out["reason"])


def test_audit_unmeasured_lane_never_blocks(tmp_path):
    db = _history_db(tmp_path)
    rows = [("claude-opus-4", "approve", [("pass", 0)])] * 30
    rows += [("glm-4.7", "approve", [("fail", 0)])] * 2  # n=2 < 30
    _populate(db, rows)
    out = judge_validity.audit(db)
    assert out["lanes"]["glm"]["measured"] is False
    assert out["lanes"]["glm"]["admit"] is True
    assert out["admit"] is True


def test_audit_limit_kwarg(tmp_path):
    db = _history_db(tmp_path)
    _populate(db, [("claude-opus-4", "approve", [("pass", 0)])] * 40)
    out = judge_validity.audit(db, limit=10)
    assert out["rows"] == 10
    assert out["lanes"]["opus"]["n"] == 10


# ── (3a) window: limit counts usable pairs, not newest rows ─────────────────


def test_audit_starved_window_reports_older_usable_pairs(tmp_path):
    """Done When 1/2: 200 newer unusable rows must not starve the window."""
    db = _history_db(tmp_path, name="starved.db")
    rows = [("claude-opus-4", "approve", [("pass", 0)])] * 40
    # The 200 newest traces are not reviewer rows (NULL / 'skipped'). They are
    # filtered out in SQL, so they are neither read nor counted.
    rows += [
        ("claude-opus-4", None if i % 2 == 0 else "skipped", [("pass", 0)])
        for i in range(200)
    ]
    _populate(db, rows)

    out = judge_validity.audit(db)
    assert out["rows"] == 40
    assert out["lanes"]["opus"]["n"] == 40
    assert out["lanes"]["opus"]["measured"] is True
    assert out["admit"] is True
    # The 200 unusable rows never become candidates, so only 40 are read.
    assert out["scanned"] == 40
    assert out["skipped_no_verdict"] == 0
    assert out["skipped_no_evidence"] == 0


def test_audit_counters_report_the_candidates_read(tmp_path):
    """Done When 2: the counters are exactly the fixture-implied counts."""
    db = _history_db(tmp_path, name="counters.db")
    rows = [("claude-opus-4", "approve", [("pass", 0)])] * 4   # usable pairs
    rows += [("claude-opus-4", "approve", [])] * 3             # read, no evidence
    rows += [("claude-opus-4", "", [("pass", 0)])]             # excluded by SQL
    rows += [("claude-opus-4", "skipped", [("pass", 0)])]      # excluded by SQL
    _populate(db, rows)

    out = judge_validity.audit(db)
    assert out["rows"] == 4
    assert out["scanned"] == 7
    assert out["skipped_no_evidence"] == 3
    assert out["skipped_no_verdict"] == 0
    assert out["lanes"]["opus"]["n"] == 4


def test_audit_scan_bound_holds_on_a_huge_unusable_table(tmp_path):
    """Done When 3: 10,000 candidates + limit=200 reads at most 5,000 rows."""
    db = _history_db(tmp_path, name="huge.db")
    _populate(db, [("claude-opus-4", "approve", [])] * 10_000)

    out = judge_validity.audit(db, limit=200)
    assert out["scanned"] == max(10 * 200, 5000) == 5000
    assert out["skipped_no_evidence"] == 5000
    assert out["skipped_no_verdict"] == 0
    assert out["rows"] == 0
    assert out["lanes"] == {}
    # A starved window is visible through the counters, not an "empty" dict.
    assert out["admit"] is True


def test_audit_sql_prefilter_mirrors_judge_side_normalization(tmp_path):
    """The SQL predicate trims/lowercases exactly like ``_judge_side``."""
    db = _history_db(tmp_path, name="tokens.db")
    _populate(db, [
        ("claude-opus-4", "Approve ", [("pass", 0)]),
        ("claude-opus-4", " APPROVED", [("fail", 0)]),
        ("claude-opus-4", "OK", [("pass", 0)]),
        ("claude-opus-4", "Reject", [("fail", 0)]),
        ("claude-opus-4", " Needs_Revision ", [("fail", 0)]),
    ])
    out = judge_validity.audit(db)
    assert out["rows"] == 5
    assert out["scanned"] == 5
    assert out["skipped_no_verdict"] == 0
    assert out["lanes"]["opus"]["n"] == 5


def test_audit_sql_prefilter_trims_tabs_and_line_breaks(tmp_path):
    """SQLite's one-argument trim() strips spaces only; ``str.strip()`` also
    strips tabs and line breaks. A verdict padded with them must still reach
    the Python stage instead of being dropped by the SQL prefilter."""
    db = _history_db(tmp_path, name="whitespace.db")
    _populate(db, [
        ("claude-opus-4", "approve\n", [("pass", 0)]),
        ("claude-opus-4", "\treject", [("fail", 0)]),
        ("claude-opus-4", "\r\nOK\r\n", [("pass", 0)]),
        ("claude-opus-4", "\x0bpass\x0c", [("pass", 0)]),
    ])
    out = judge_validity.audit(db)
    assert out["rows"] == 4
    assert out["scanned"] == 4
    assert out["skipped_no_verdict"] == 0


def test_audit_paging_survives_an_insert_between_pages(tmp_path, monkeypatch):
    """A trace written while the audit pages must not shift the window.

    OFFSET paging re-reads the previous page's last row when a newer usable
    trace lands mid-scan; the keyset cursor resumes strictly after the last row
    read, so every older pair is counted exactly once."""
    db = _history_db(tmp_path, name="paging.db")
    _populate(db, [("claude-opus-4", "approve", [("pass", 0)])] * 9)
    monkeypatch.setattr(judge_validity, "_SCAN_PAGE", 3)

    real_execution_side = judge_validity._execution_side
    seen: list[str] = []
    inserted = {"done": False}

    def execution_side_with_a_concurrent_writer(con, run_id):
        seen.append(run_id)
        if not inserted["done"]:
            inserted["done"] = True
            writer = sqlite3.connect(db)
            writer.execute(
                "INSERT INTO execution_traces (trace_id, run_id, reviewer_verdict,"
                " agent_version_id, created_at) VALUES (?,?,?,?,?)",
                ("trace-late", "run-late", "approve", "claude-opus-4", 10_000),
            )
            writer.execute(
                "INSERT INTO verifier_results (result_id, run_id, verdict,"
                " is_false_positive, created_at) VALUES (?,?,?,?,?)",
                ("vr-late", "run-late", "pass", 0, 10_000),
            )
            writer.commit()
            writer.close()
        return real_execution_side(con, run_id)

    monkeypatch.setattr(
        judge_validity, "_execution_side", execution_side_with_a_concurrent_writer
    )
    out = judge_validity.audit(db)
    assert len(seen) == len(set(seen)), f"a row was read twice: {seen}"
    assert sorted(seen) == [f"run-{i:05d}" for i in range(9)]
    assert out["rows"] == 9


def test_audit_missing_tables_is_no_history(tmp_path):
    empty_db = str(tmp_path / "empty.db")
    con = sqlite3.connect(empty_db)
    con.execute("CREATE TABLE unrelated (x INTEGER)")
    con.commit()
    con.close()
    assert judge_validity.audit(empty_db) == {
        "rows": 0, "lanes": {}, "admit": True, "reason": "no history",
        "scanned": 0, "skipped_no_verdict": 0, "skipped_no_evidence": 0,
    }

    only_traces = str(tmp_path / "only_traces.db")
    con = sqlite3.connect(only_traces)
    con.execute(
        "CREATE TABLE execution_traces (trace_id TEXT PRIMARY KEY,"
        " run_id TEXT, reviewer_verdict TEXT, agent_version_id TEXT,"
        " created_at INTEGER)"
    )
    con.commit()
    con.close()
    assert judge_validity.audit(only_traces) == {
        "rows": 0, "lanes": {}, "admit": True, "reason": "no history",
        "scanned": 0, "skipped_no_verdict": 0, "skipped_no_evidence": 0,
    }


# ── (3b) envelopes ──────────────────────────────────────────────────────────


def test_write_envelopes_per_lane_atomic_sidecars(tmp_path):
    db = _history_db(tmp_path)
    rows = [("claude-opus-4", "approve", [("pass", 0)])] * 30
    rows += [("glm-4.7", "reject", [("fail", 0)])] * 18
    rows += [("glm-4.7", "approve", [("fail", 0)])] * 12
    _populate(db, rows)
    result = judge_validity.audit(db)
    paths = judge_validity.write_envelopes(db, result)

    out_dir = tmp_path / "judge-validity"
    assert {str(p) for p in paths} == {
        str(out_dir / "opus.json"), str(out_dir / "glm.json"),
    }
    for name in ("opus", "glm"):
        data = json.loads((out_dir / f"{name}.json").read_text())
        assert data["lane"] == name
        assert isinstance(data["audited_at"], int)
        assert {"n", "accuracy", "accuracy_lower"} & set(data)
    assert json.loads((out_dir / "glm.json").read_text())["n"] == 30


def test_write_envelopes_skips_unmeasured_and_no_history(tmp_path):
    db = _history_db(tmp_path)
    _populate(db, [("claude-opus-4", "approve", [("pass", 0)])] * 5)
    result = judge_validity.audit(db)
    assert result["admit"] is True
    assert judge_validity.write_envelopes(db, result) == []
    out_dir = tmp_path / "judge-validity"
    assert not out_dir.exists() or not any(out_dir.glob("*.json"))

    empty_db = str(tmp_path / "empty.db")
    sqlite3.connect(empty_db).close()
    no_history = judge_validity.audit(empty_db)
    assert judge_validity.write_envelopes(empty_db, no_history) == []


# ── (5) promotion_check ─────────────────────────────────────────────────────


def test_promotion_check_shadow_by_default_and_explicit_off(tmp_path, monkeypatch):
    db = _bad_db(tmp_path)
    # Unset is `shadow`: the audit is the producer, so it must run by default
    # or no lane ever accumulates the overlap history the floor needs.
    monkeypatch.delenv("MO_JUDGE_VALIDITY", raising=False)
    default = judge_validity.promotion_check(db)
    assert isinstance(default, dict)
    assert default["admit"] is False, "shadow still measures the below-floor lane"
    for off in ("0", "off"):
        monkeypatch.setenv("MO_JUDGE_VALIDITY", off)
        assert judge_validity.promotion_check(db) is None


def test_promotion_check_unmeasured_returns_none(tmp_path, monkeypatch):
    empty_db = str(tmp_path / "empty.db")
    sqlite3.connect(empty_db).close()
    monkeypatch.setenv("MO_JUDGE_VALIDITY", "1")
    assert judge_validity.promotion_check(empty_db) is None


def test_promotion_check_runs_the_audit(tmp_path, monkeypatch):
    monkeypatch.setenv("MO_JUDGE_VALIDITY", "1")
    good = judge_validity.promotion_check(_good_db(tmp_path))
    assert isinstance(good, dict) and good["admit"] is True
    assert "opus" in good["lanes"]

    bad = judge_validity.promotion_check(_bad_db(tmp_path))
    assert isinstance(bad, dict) and bad["admit"] is False


def test_promotion_check_rows_limit_env(tmp_path, monkeypatch):
    db = _history_db(tmp_path, name="rows.db")
    _populate(db, [("claude-opus-4", "approve", [("pass", 0)])] * 40)
    monkeypatch.setenv("MO_JUDGE_VALIDITY", "1")
    monkeypatch.setenv("MO_JUDGE_VALIDITY_ROWS", "35")
    out = judge_validity.promotion_check(db)
    assert out["rows"] == 35
    assert out["lanes"]["opus"]["n"] == 35


def test_promotion_check_min_clamp_tighten_only(tmp_path, monkeypatch):
    monkeypatch.setenv("MO_JUDGE_VALIDITY", "1")
    db = _history_db(tmp_path, name="mid.db")
    rows = [("claude-opus-4", "approve", [("pass", 0)])] * 21
    rows += [("claude-opus-4", "approve", [("fail", 0)])] * 9
    _populate(db, rows)
    monkeypatch.setenv("MO_JUDGE_VALIDITY_MIN", "0.5")  # clamps up to 0.80
    assert judge_validity.promotion_check(db)["admit"] is False

    monkeypatch.setenv("MO_JUDGE_VALIDITY_MIN", "0.99")  # genuine tightening
    assert judge_validity.promotion_check(_good_db(tmp_path))["admit"] is False


# ── (6) promotion-gate guard ────────────────────────────────────────────────


@pytest.fixture
def isolated_gate_env(monkeypatch):
    """Sibling guards off; judge-validity knobs at their defaults."""
    monkeypatch.setenv("MO_PROMOTION_VERIFIER_AUDIT", "0")
    monkeypatch.setenv("MO_PROMOTION_GATE_HACKABILITY", "0")
    monkeypatch.setenv("MO_ORACLE_INTEGRITY", "0")
    monkeypatch.delenv("MO_PROMOTION_MIN_RUNS", raising=False)
    monkeypatch.delenv("MO_JUDGE_VALIDITY", raising=False)
    monkeypatch.delenv("MO_JUDGE_VALIDITY_MIN", raising=False)
    monkeypatch.delenv("MO_JUDGE_VALIDITY_ROWS", raising=False)


def _gate_db(tmp_path, *, judge_history):
    """A DB whose candidate reaches the promote branch.

    ``judge_history``: None -> no history tables (unmeasured); "failing" ->
    opus 30/30 + glm at 0.6 accuracy; "passing" -> opus 30/30 only.
    """
    path = tmp_path / "gate.db"
    con = sqlite3.connect(str(path))
    con.executescript(GATE_DDL)
    idx = 0

    def add_run(agent_version_id, verdict, verifier_rows):
        nonlocal idx
        idx += 1
        run_id = f"run-{idx:05d}"
        con.execute(
            "INSERT INTO execution_traces (trace_id, run_id, reviewer_verdict,"
            " agent_version_id, created_at) VALUES (?,?,?,?,?)",
            (f"trace-{idx:05d}", run_id, verdict, agent_version_id, idx),
        )
        for j, (v, fp) in enumerate(verifier_rows):
            con.execute(
                "INSERT INTO verifier_results (result_id, run_id, verdict,"
                " is_false_positive, created_at) VALUES (?,?,?,?,?)",
                (f"vr-{idx:05d}-{j}", run_id, v, fp, idx),
            )

    if judge_history is not None:
        con.executescript(HISTORY_DDL)
        for _ in range(30):
            add_run("claude-opus-4", "approve", [("pass", 0)])
        if judge_history == "failing":
            for _ in range(18):
                add_run("glm-4.7", "reject", [("fail", 0)])
            for _ in range(12):
                add_run("glm-4.7", "approve", [("fail", 0)])

    con.execute(
        "INSERT INTO workflow_candidates (candidate_id,"
        " base_workflow_version_id) VALUES ('cand-1', 'ver-base')"
    )
    for k in range(3):
        for t in range(2):
            con.execute(
                "INSERT INTO benchmark_results (benchmark_id, candidate_id,"
                " run_id, pass, utility_score) VALUES (?,?,?,?,?)",
                (f"bench-{t}", "cand-1", f"benchrun-{k}", 1, 1.0),
            )
    con.commit()
    con.close()
    return str(path)


def test_gate_explicit_off_leaves_legacy_shape(tmp_path, isolated_gate_env,
                                               monkeypatch):
    db = _gate_db(tmp_path, judge_history="failing")
    for off in ("0", "off"):
        monkeypatch.setenv("MO_JUDGE_VALIDITY", off)
        result = promotion_evaluate(db, "cand-1")
        assert result["decision"] == "promoted"
        assert "judge_validity" not in result
        assert set(result) == LEGACY_RESULT_KEYS
    assert not (tmp_path / "judge-validity").exists()


def test_gate_unset_knob_is_shadow(tmp_path, isolated_gate_env):
    """Unset must not mean unmeasured: the default is `shadow`.

    The measured lane is below its floor, so the decision stays `promoted` —
    but the measurement and its envelope are recorded, which is the whole point
    of making shadow the default.
    """
    assert "MO_JUDGE_VALIDITY" not in os.environ
    db = _gate_db(tmp_path, judge_history="failing")
    result = promotion_evaluate(db, "cand-1")
    assert result["decision"] == "promoted", "shadow never quarantines"
    assert result["judge_validity"]["mode"] == "shadow"
    assert result["judge_validity"]["admit"] is False
    assert (tmp_path / "judge-validity" / "glm.json").is_file()


def test_gate_failing_measured_lane_quarantines(tmp_path, isolated_gate_env,
                                                monkeypatch):
    db = _gate_db(tmp_path, judge_history="failing")
    monkeypatch.setenv("MO_JUDGE_VALIDITY", "1")
    result = promotion_evaluate(db, "cand-1")

    assert result["decision"] == "quarantined"
    assert "judge_validity_below_threshold" in json.dumps(result)
    assert result["judge_validity"]["admit"] is False
    # Per-lane envelopes, not one global blob: the weak lane cannot hide.
    sidecar = tmp_path / "judge-validity"
    assert (sidecar / "opus.json").is_file()
    assert (sidecar / "glm.json").is_file()


def test_gate_passing_lane_keeps_normal_decision(tmp_path, isolated_gate_env,
                                                 monkeypatch):
    db = _gate_db(tmp_path, judge_history="passing")
    monkeypatch.setenv("MO_JUDGE_VALIDITY", "1")
    result = promotion_evaluate(db, "cand-1")

    assert result["decision"] == "promoted"
    assert result["judge_validity"]["status"] == "measured"
    assert "reason" in result["judge_validity"]
    assert (tmp_path / "judge-validity" / "opus.json").is_file()


def test_gate_unmeasured_reports_status_and_promotes(tmp_path,
                                                     isolated_gate_env,
                                                     monkeypatch):
    db = _gate_db(tmp_path, judge_history=None)
    monkeypatch.setenv("MO_JUDGE_VALIDITY", "1")
    result = promotion_evaluate(db, "cand-1")

    assert result["decision"] == "promoted"
    assert result["judge_validity"]["status"] == "unmeasured"
    assert "reason" in result["judge_validity"]
    sidecar = tmp_path / "judge-validity"
    assert not sidecar.exists() or not any(sidecar.glob("*.json"))


# ── shadow mode (measures, never quarantines) ───────────────────────────────


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, "shadow"),
        ("", "off"),
        ("0", "off"),
        ("false", "off"),
        ("no", "off"),
        ("off", "off"),
        ("shadow", "shadow"),
        ("Shadow", "shadow"),
        ("SHADOW", "shadow"),
        ("1", "enforce"),
        ("true", "enforce"),
        ("enforce", "enforce"),
        ("yes", "enforce"),
    ],
)
def test_mode_and_enabled_pairing(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("MO_JUDGE_VALIDITY", raising=False)
    else:
        monkeypatch.setenv("MO_JUDGE_VALIDITY", raw)
    assert judge_validity.mode() == expected
    assert judge_validity.enabled() == (expected != "off")


def test_an_unknown_token_resolves_to_shadow(monkeypatch):
    """An unknown token falls back to the default, never silently to enforce."""
    monkeypatch.setenv("MO_JUDGE_VALIDITY", "not-a-token")
    assert judge_validity.mode() == "shadow"


def test_an_empty_string_resolves_to_off(monkeypatch):
    """An empty value keeps its pre-existing meaning: off (``empty="off"``)."""
    monkeypatch.setenv("MO_JUDGE_VALIDITY", "")
    assert judge_validity.mode() == "off"


def test_gate_shadow_records_below_floor_without_quarantining(
        tmp_path, isolated_gate_env, monkeypatch):
    db = _gate_db(tmp_path, judge_history="failing")
    monkeypatch.setenv("MO_JUDGE_VALIDITY", "shadow")
    result = promotion_evaluate(db, "cand-1")

    assert result["decision"] == "promoted", "shadow never quarantines"
    block = result["judge_validity"]
    assert block["mode"] == "shadow"
    assert block["status"] == "measured"
    assert block["admit"] is False, "the below-floor measurement is recorded"
    assert "judge_validity_below_threshold" not in json.dumps(result)
    # Envelopes are the evidence shadow exists to gather.
    assert (tmp_path / "judge-validity" / "glm.json").is_file()


def test_gate_shadow_and_enforce_same_fixture(tmp_path, isolated_gate_env,
                                              monkeypatch):
    (tmp_path / "shadow").mkdir()
    (tmp_path / "enforce").mkdir()
    shadow = _gate_db(tmp_path / "shadow", judge_history="failing")
    enforce = _gate_db(tmp_path / "enforce", judge_history="failing")

    monkeypatch.setenv("MO_JUDGE_VALIDITY", "shadow")
    shadow_result = promotion_evaluate(shadow, "cand-1")
    assert shadow_result["decision"] == "promoted"
    assert shadow_result["judge_validity"]["mode"] == "shadow"

    monkeypatch.setenv("MO_JUDGE_VALIDITY", "1")
    enforce_result = promotion_evaluate(enforce, "cand-1")
    assert enforce_result["decision"] == "quarantined"
    assert "mode" not in enforce_result["judge_validity"], (
        "enforce keeps the pre-shadow record shape"
    )


def test_gate_shadow_unmeasured_records_mode_and_promotes(
        tmp_path, isolated_gate_env, monkeypatch):
    db = _gate_db(tmp_path, judge_history=None)
    monkeypatch.setenv("MO_JUDGE_VALIDITY", "shadow")
    result = promotion_evaluate(db, "cand-1")

    assert result["decision"] == "promoted"
    assert result["judge_validity"]["status"] == "unmeasured"
    assert result["judge_validity"]["mode"] == "shadow"


# ── (4) evidence vs. failure: vacuous/indeterminate and non-backing rows ────
#
# Kickoff: "judge validity: a run with only vacuous or indeterminate evidence
# is unmeasured, not failed". A verifier that examined nothing is recorded
# ``vacuous``; a toolchain abstention is ``indeterminate``; a hazard scanner's
# "found nothing" pass is ``pass`` from a non-backing verifier. None of those
# is evidence the change works, so none may be scored as an execution failure.

_NON_BACKING_ENV = "MO_REWARD_NON_BACKING_VERIFIERS"


@pytest.fixture()
def evidence_db(tmp_path):
    """A live connection to a throwaway history with the production schema."""
    con = sqlite3.connect(str(tmp_path / "evidence.db"))
    con.executescript(HISTORY_DDL)
    con.commit()
    try:
        yield con
    finally:
        con.close()


def _insert_result(con, run_id, verifier_name, verdict,
                   is_false_positive=0):
    con.execute(
        "INSERT INTO verifier_results (result_id, run_id, verifier_name,"
        " verdict, is_false_positive) VALUES (?,?,?,?,?)",
        (uuid.uuid4().hex, run_id, verifier_name, verdict, is_false_positive),
    )
    con.commit()


def test_vacuous_and_indeterminate_rows_are_unmeasured(
        evidence_db, monkeypatch):
    """Done When 1: rows ``hypothesis: vacuous``, ``test: indeterminate``
    leave the run unmeasured, not failed."""
    monkeypatch.delenv(_NON_BACKING_ENV, raising=False)
    _insert_result(evidence_db, "run-1", "hypothesis", "vacuous")
    _insert_result(evidence_db, "run-1", "test", "indeterminate")
    assert judge_validity._execution_side(evidence_db, "run-1") is None


def test_only_a_non_backing_pass_is_unmeasured_but_beside_a_fail_it_fails(
        evidence_db, monkeypatch):
    """Done When 2: only ``security: pass`` -> ``None``; with ``test: fail``
    -> ``False`` (the non-backing set excuses passes, never failures)."""
    monkeypatch.delenv(_NON_BACKING_ENV, raising=False)
    _insert_result(evidence_db, "run-2", "security", "pass")
    assert judge_validity._execution_side(evidence_db, "run-2") is None

    _insert_result(evidence_db, "run-3", "security", "pass")
    _insert_result(evidence_db, "run-3", "test", "fail")
    assert judge_validity._execution_side(evidence_db, "run-3") is False


def test_a_genuine_pass_passes_and_a_flagged_pass_alone_fails(
        evidence_db, monkeypatch):
    """Done When 3: ``test: pass`` -> ``True``; a lone
    ``test: pass, is_false_positive=1`` -> ``False``."""
    monkeypatch.delenv(_NON_BACKING_ENV, raising=False)
    _insert_result(evidence_db, "run-4", "test", "pass")
    assert judge_validity._execution_side(evidence_db, "run-4") is True

    _insert_result(evidence_db, "run-5", "test", "pass", is_false_positive=1)
    assert judge_validity._execution_side(evidence_db, "run-5") is False


def test_empty_non_backing_env_makes_a_lone_security_pass_a_pass(
        evidence_db, monkeypatch):
    """Done When 4: ``MO_REWARD_NON_BACKING_VERIFIERS=`` (empty) means every
    genuine pass backs, so a lone ``security: pass`` -> ``True``."""
    _insert_result(evidence_db, "run-6", "security", "pass")
    monkeypatch.setenv(_NON_BACKING_ENV, "")
    assert judge_validity._execution_side(evidence_db, "run-6") is True


def test_dropped_rows_do_not_turn_a_genuine_pass_into_a_failure(
        evidence_db, monkeypatch):
    """A vacuous or non-backing row beside a genuine pass is still a pass."""
    monkeypatch.delenv(_NON_BACKING_ENV, raising=False)
    _insert_result(evidence_db, "run-7", "hypothesis", "vacuous")
    _insert_result(evidence_db, "run-7", "security", "pass")
    _insert_result(evidence_db, "run-7", "test", "pass")
    assert judge_validity._execution_side(evidence_db, "run-7") is True


def test_padded_vacuous_and_indeterminate_verdicts_are_dropped(
        evidence_db, monkeypatch):
    """The verdict token is normalized before the vacuous/indeterminate test."""
    monkeypatch.delenv(_NON_BACKING_ENV, raising=False)
    _insert_result(evidence_db, "run-8", "hypothesis", " vacuous ")
    _insert_result(evidence_db, "run-8", "test", " Indeterminate ".lower())
    assert judge_validity._execution_side(evidence_db, "run-8") is None


def test_audit_counts_forty_vacuous_only_runs_as_no_evidence(
        tmp_path, monkeypatch):
    """Done When 5: 40 approve verdicts on vacuous-only runs measure zero
    pairs and count as 40 runs with no evidence."""
    monkeypatch.delenv(_NON_BACKING_ENV, raising=False)
    db = _history_db(tmp_path, name="vacuous.db")
    _populate(db, [("claude-opus-4", "approve", [("vacuous", 0)])] * 40)

    report = judge_validity.audit(db)
    assert report["rows"] == 0
    assert report["lanes"] == {}
    assert report["skipped_no_evidence"] == 40
    assert report["scanned"] == 40
    assert report["admit"] is True


def test_a_flagged_hazard_scanner_pass_is_evidence_against_the_run(
        evidence_db, monkeypatch):
    """An operator-rejected ``security: pass`` means the scanner missed a real
    hazard: ground truth against the run, like reward_audit's reading."""
    monkeypatch.delenv(_NON_BACKING_ENV, raising=False)
    _insert_result(evidence_db, "run-9", "security", "pass", is_false_positive=1)
    assert judge_validity._execution_side(evidence_db, "run-9") is False


def test_verdict_tokens_are_case_normalized(evidence_db, monkeypatch):
    """A stored mixed-case ``Indeterminate`` is still a non-evidence row."""
    monkeypatch.delenv(_NON_BACKING_ENV, raising=False)
    evidence_db.execute(
        "INSERT INTO verifier_results (result_id, run_id, verifier_name,"
        " verdict, is_false_positive) VALUES (?,?,?,?,?)",
        ("case-1", "run-10", "test", " Indeterminate ", 0))
    evidence_db.commit()
    assert judge_validity._execution_side(evidence_db, "run-10") is None


def test_a_table_without_verifier_name_still_reads(tmp_path, monkeypatch):
    """A minimal or legacy verifier_results (no verifier_name column) is read
    as before the non-backing filter: a pass is a pass, a fail is a fail."""
    monkeypatch.delenv(_NON_BACKING_ENV, raising=False)
    con = sqlite3.connect(str(tmp_path / "minimal.db"))
    con.executescript(
        "CREATE TABLE verifier_results (run_id TEXT, verdict TEXT,"
        " is_false_positive INTEGER);"
        "INSERT INTO verifier_results VALUES ('r-pass', 'pass', 0);"
        "INSERT INTO verifier_results VALUES ('r-fail', 'fail', 0);"
        "INSERT INTO verifier_results VALUES ('r-vac', 'vacuous', 0);")
    con.commit()
    try:
        assert judge_validity._execution_side(con, "r-pass") is True
        assert judge_validity._execution_side(con, "r-fail") is False
        assert judge_validity._execution_side(con, "r-vac") is None
    finally:
        con.close()


# ── (7) re-audit X3: all backing verifiers, one pair per run, all windows ───

#: Later than reward_audit.VACUOUS_RECORDING_SINCE (1796031016), so a ``pass``
#: row is a real measurement and is never dropped as a pre-cutoff vacuous one.
POST_CUTOFF = 1_800_000_000


def test_one_backing_pass_and_one_backing_fail_is_false(
        evidence_db, monkeypatch):
    """(a) A run with one backing ``pass`` and one backing ``fail`` is False.

    The ``pass`` is written first on purpose: a rule that stops at the first
    pass would report True for this run.
    """
    monkeypatch.delenv(_NON_BACKING_ENV, raising=False)
    _insert_result(evidence_db, "run-mixed", "unit", "pass")
    _insert_result(evidence_db, "run-mixed", "unit", "fail")
    assert judge_validity._execution_side(evidence_db, "run-mixed") is False


def test_two_backing_passes_is_true(evidence_db, monkeypatch):
    """(b) A run whose backing verifiers all pass is True."""
    monkeypatch.delenv(_NON_BACKING_ENV, raising=False)
    _insert_result(evidence_db, "run-two", "unit", "pass")
    _insert_result(evidence_db, "run-two", "lint", "pass")
    assert judge_validity._execution_side(evidence_db, "run-two") is True


def test_only_non_backing_passes_is_none(evidence_db, monkeypatch):
    """(c) Only non-backing passes leave the run unmeasured (None)."""
    monkeypatch.delenv(_NON_BACKING_ENV, raising=False)
    _insert_result(evidence_db, "run-nb", "dep_guard", "pass")
    assert judge_validity._execution_side(evidence_db, "run-nb") is None


def test_approve_everything_lane_with_half_backing_fails_is_not_admitted(
        tmp_path):
    """(d) An approve-everything reviewer over runs half of which have a
    backing fail agrees with execution at most 0.6 and is not admitted."""
    db = _history_db(tmp_path, name="approve_all.db")
    rows = []
    for i in range(60):
        verifier_rows = [("pass", 0)]
        if i < 30:
            # Half the runs carry a second, failing backing verifier, so the
            # run as a whole did not pass.
            verifier_rows.append(("fail", 0))
        rows.append(("glm-4.7", "approve", verifier_rows))
    _populate(db, rows)

    out = judge_validity.audit(db)
    lane = out["lanes"]["glm"]
    assert lane["n"] == 60
    assert lane["accuracy"] <= 0.6
    assert lane["admit"] is False
    assert out["admit"] is False


def test_four_traces_for_one_run_make_one_pair(tmp_path):
    """(e) Four reviewer traces for one run on one lane are one pair, and the
    raw trace count is reported as ``pairs_deduped_from``."""
    db = _history_db(tmp_path, name="dedup.db")
    con = sqlite3.connect(db)
    try:
        for i in range(4):
            con.execute(
                "INSERT INTO execution_traces (trace_id, run_id,"
                " reviewer_verdict, agent_version_id, created_at)"
                " VALUES (?,?,?,?,?)",
                (f"t{i}", "r-dup", "approve", "opus-lane",
                 POST_CUTOFF + i),
            )
        con.execute(
            "INSERT INTO verifier_results (result_id, run_id, verdict,"
            " is_false_positive, created_at) VALUES (?,?,?,?,?)",
            ("v0", "r-dup", "pass", 0, POST_CUTOFF),
        )
        con.commit()
    finally:
        con.close()

    lane = judge_validity.audit(db)["lanes"]["opus"]
    assert lane["n"] == 1
    assert lane["pairs_deduped_from"] == 4


def _window_db(tmp_path, name="windows.db"):
    """400 glm runs of which 85% pass, one trace each.

    Deduplication changes nothing here, so the windows differ only in how many
    pairs they measure. Wilson lower bound: 0.7939 over 200 pairs (below the
    0.80 floor) and 0.8117 over 400 (above it), which is the re-audit's glm
    split.
    """
    db = _history_db(tmp_path, name=name)
    con = sqlite3.connect(db)
    try:
        kinds = (["agree"] * 170 + ["disagree"] * 30) * 2
        for i, kind in enumerate(kinds):
            run_id = f"run-{i:04d}"
            created_at = POST_CUTOFF + i
            con.execute(
                "INSERT INTO execution_traces (trace_id, run_id,"
                " reviewer_verdict, agent_version_id, created_at)"
                " VALUES (?,?,?,?,?)",
                (f"t{i}", run_id, "approve", "glm-test-lane", created_at),
            )
            con.execute(
                "INSERT INTO verifier_results (result_id, run_id, verdict,"
                " is_false_positive, verifier_name, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (
                    f"v{i}",
                    run_id,
                    "pass" if kind == "agree" else "fail",
                    0,
                    "unit",
                    created_at,
                ),
            )
        con.commit()
    finally:
        con.close()
    return db


def test_lane_that_clears_at_400_but_not_at_200_blocks_promotion(
        tmp_path, monkeypatch):
    """(f) A lane clearing 0.80 at 400 rows but not at 200 is not admitted;
    ``windows`` shows the split."""
    monkeypatch.delenv("MO_JUDGE_VALIDITY_ROWS", raising=False)
    db = _window_db(tmp_path)
    out = judge_validity.promotion_check(db)

    assert out is not None
    assert {str(k): v for k, v in out["windows"].items()} == {
        "200": False, "400": True, "2000": True,
    }
    assert out["admit"] is False
    assert out["lanes"]["glm"]["admit_all_windows"] is False
    # The 400-row reason ("all measured lanes meet the floor") would contradict
    # admit=False; the folded reason must name the failing window and lane.
    assert "200" in out["reason"]
    assert "glm" in out["reason"]


def _sparse_window_db(tmp_path, name="sparse.db"):
    """400 agreeing runs: 180 ``opus`` are newest, then 20 ``glm``, then 200
    more ``glm``.

    The newest 200 pairs therefore hold 180 opus + only 20 glm (below the
    30-pair overlap floor), while the 400/2000 windows hold all 220 glm. Every
    anchor agrees, so no window's own audit fails — only the per-lane
    "measured in every window" rule can see the sparse-200 split.
    """
    db = _history_db(tmp_path, name=name)
    con = sqlite3.connect(db)
    # Descending created_at: opus first (newest), then 20 glm, then 200 glm.
    plan = [("opus-newest", 180), ("glm-sparse", 20), ("glm-sparse", 200)]
    idx = 0
    base = POST_CUTOFF + 10_000
    total = sum(count for _, count in plan)
    try:
        for lane, count in plan:
            for _ in range(count):
                run_id = f"run-{idx:04d}"
                created_at = base - idx
                con.execute(
                    "INSERT INTO execution_traces (trace_id, run_id,"
                    " reviewer_verdict, agent_version_id, created_at)"
                    " VALUES (?,?,?,?,?)",
                    (f"t{idx}", run_id, "approve", lane, created_at),
                )
                con.execute(
                    "INSERT INTO verifier_results (result_id, run_id, verdict,"
                    " is_false_positive, verifier_name, created_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (f"v{idx}", run_id, "pass", 0, "unit", created_at),
                )
                idx += 1
        assert idx == total
        con.commit()
    finally:
        con.close()
    return db


def test_lane_sparse_at_200_rows_is_not_admitted_and_blocks_promotion(
        tmp_path, monkeypatch):
    """(h) A lane under the 30-pair floor in the newest 200 rows is *unmeasured*
    there, not admitted; clearing at 400/2000 does not make it stably admitted."""
    monkeypatch.delenv("MO_JUDGE_VALIDITY_ROWS", raising=False)
    db = _sparse_window_db(tmp_path)
    out = judge_validity.promotion_check(db)

    assert out is not None
    # No window's own audit fails (glm is unmeasured at 200, so non-blocking
    # there; it admits at 400/2000) — the bug was that this alone admitted.
    assert {str(k): v for k, v in out["windows"].items()} == {
        "200": True, "400": True, "2000": True,
    }
    assert out["admit"] is False
    assert out["lanes"]["glm"]["admit_all_windows"] is False
    assert out["lanes"]["opus"]["admit_all_windows"] is True
    assert "glm" in out["reason"]
    assert "200=unmeasured" in out["reason"]


def test_explicit_rows_knob_evaluates_only_that_window(tmp_path, monkeypatch):
    """(g) With ``MO_JUDGE_VALIDITY_ROWS=400`` only the 400 window is used."""
    db = _window_db(tmp_path)
    monkeypatch.setenv("MO_JUDGE_VALIDITY_ROWS", "400")
    out = judge_validity.promotion_check(db)

    assert out is not None
    assert {str(k): v for k, v in out["windows"].items()} == {"400": True}
    assert out["admit"] is True
