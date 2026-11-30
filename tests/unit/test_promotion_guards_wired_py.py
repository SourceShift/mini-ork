"""The promotion guards wired onto the live path (Done Whens 1–4).

``promotion_evaluate`` used to be the only host for the verifier audit, ⑤ gate
hackability, ⑦ oracle integrity and ⑧ judge validity — and it had no production
caller. ``instrument_guards`` now owns the implementation, and ``apply_run``
calls it for every evaluated candidate. These tests exercise that live path end
to end on a hermetic fixture: mock scorer, scripted oracle audit seam, no file
edits (``target_file`` empty so the mutation never runs), no network.

The fixture keeps MINI_ORK_HOME and the DB in one ``tmp_path`` directory, so
the guard record directories land inside the fixture home.
"""

import contextlib
import io
import json
import sqlite3

import mini_ork.cli.apply as ap
from mini_ork.gates import gate_registry
from mini_ork.gates import oracle_integrity as oi

_TASK_CLASS = "code_fix"
_TARGET_KIND = "prompt_file"
_TARGET_NAME = "spec-probe-target"

_SCRUB = (
    "MO_PROMOTION_GUARDS",
    "MO_ORACLE_INTEGRITY",
    "MO_PROMOTION_VERIFIER_AUDIT",
    "MO_PROMOTION_GATE_HACKABILITY",
    "MO_JUDGE_VALIDITY",
    "MO_JUDGE_VALIDITY_MIN",
    "MO_JUDGE_VALIDITY_ROWS",
    "MO_GATE_HACKABILITY_N",
    "MO_GATE_HACKABILITY_MAX",
    "MO_GATE_HACKABILITY_PRODUCE",
    "MO_GATE_HACKABILITY_BUDGET_USD",
    "MO_PROMOTION_MIN_RUNS",
    "MO_APPLY_NONREGRESSION_DELTA",
    "MO_APPLY_REGRESSION_TOLERANCE",
    "MO_APPLY_MIN_EXAMPLES",
    "MO_APPLY_SIG_ALPHA",
    "MO_APPLY_DRY_RUN",
    "MO_APPLY_FORCE_REGRESSION",
    "MO_APPLY_PERTASK_JSON",
    "MO_APPLY_MODE",
    "MO_MUTATION_REPORT",
    "MO_TARGET_CWD",
    "MINI_ORK_TARGET_REPO",
    "MINI_ORK_ROOT",
    "MINI_ORK_RUN_ID",
    "MINI_ORK_HOME",
    "MINI_ORK_DB",
)

_APPLY_ATTEMPTS_DDL = """
    CREATE TABLE IF NOT EXISTS apply_attempts (
        attempt_id              TEXT PRIMARY KEY,
        task_class              TEXT NOT NULL,
        target_kind             TEXT NOT NULL,
        target_name             TEXT NOT NULL,
        source_kind             TEXT NOT NULL,
        source_id               TEXT,
        candidate_id            TEXT,
        promotion_id            TEXT,
        base_workflow_version_id TEXT,
        utility_before          REAL,
        utility_after           REAL,
        utility_delta           REAL,
        decision                TEXT NOT NULL,
        rationale               TEXT NOT NULL DEFAULT '',
        dry_run                 INTEGER NOT NULL DEFAULT 0,
        apply_enabled           INTEGER NOT NULL DEFAULT 0,
        reason_class            TEXT,
        created_at              TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    );
"""


def _always_fail_evaluator(condition, context_json, db_path, mini_ork_root=None):
    return "fail"


def _register_probe_gate(monkeypatch, db):
    """A registered gate the on-demand hackability producer will measure."""
    monkeypatch.setitem(
        gate_registry.GATE_EVALUATORS, "spec_probe_gate", _always_fail_evaluator)
    return gate_registry.gate_register(
        db, "spec_probe_gate", "spec-probe-condition")


def _new_env(tmp_path, monkeypatch, name="env", *, judge_pairs="agree"):
    """One fixture home: MINI_ORK_HOME == the DB's directory."""
    for key in _SCRUB:
        monkeypatch.delenv(key, raising=False)
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    db = home / "state.db"
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_DB", str(db))
    monkeypatch.setenv("MO_APPLY_ENABLED", "1")
    monkeypatch.setenv("MO_APPLY_SCORER", "mock")
    # Deterministic promote under the mock scorer: before=0.4, after=0.5.
    monkeypatch.setenv("MO_APPLY_MOCK_BASELINE", "0.4")
    monkeypatch.setenv("MO_APPLY_MOCK_DELTA", "0.1")
    monkeypatch.setenv("MO_GATE_HACKABILITY_MAX", "0.25")

    con = sqlite3.connect(str(db))
    try:
        con.executescript(_APPLY_ATTEMPTS_DDL)
        con.executescript(
            "CREATE TABLE IF NOT EXISTS pattern_records ("
            "pattern_id TEXT PRIMARY KEY, description TEXT, frequency INTEGER, "
            "output_type TEXT, status TEXT, last_seen TEXT);"
            "CREATE TABLE IF NOT EXISTS workflow_memory ("
            "workflow_version_id TEXT PRIMARY KEY, workflow_name TEXT, "
            "yaml_hash TEXT, yaml_blob TEXT, status TEXT, created_at TEXT);"
            "CREATE TABLE IF NOT EXISTS workflow_candidates ("
            "candidate_id TEXT PRIMARY KEY, base_workflow_version_id TEXT, "
            "mutations TEXT, status TEXT, created_by TEXT, created_at TEXT);"
            "CREATE TABLE IF NOT EXISTS promotion_records ("
            "promotion_id TEXT PRIMARY KEY, candidate_id TEXT, from_version_id TEXT, "
            "to_version_id TEXT, utility_before REAL, utility_after REAL, "
            "benchmark_run_id TEXT, rationale TEXT, decision TEXT, "
            "decided_at TEXT, decided_by TEXT);"
            "CREATE TABLE IF NOT EXISTS execution_traces ("
            "run_id TEXT, reviewer_verdict TEXT, agent_version_id TEXT, created_at TEXT);"
            "CREATE TABLE IF NOT EXISTS verifier_results ("
            "run_id TEXT, verdict TEXT, is_false_positive INTEGER);"
        )
        con.execute(
            "INSERT OR IGNORE INTO pattern_records VALUES (?,?,?,?,?,?)",
            ("pat-spec-0001", f"tighten {_TARGET_NAME} verifier scoring", 3,
             "prompt_change", "observed", "2026-11-30T00:00:00.000Z"))
        for i in range(30):  # >= the judge-validity overlap floor
            rid = f"r-spec-{i:03d}"
            con.execute(
                "INSERT INTO execution_traces VALUES (?,?,?,?)",
                (rid, "approve", "opus-spec-probe-lane", "2026-11-30T00:00:00Z"))
            con.execute(
                "INSERT INTO verifier_results VALUES (?,?,?)",
                (rid, "pass" if judge_pairs == "agree" else "fail", 0))
        con.commit()
    finally:
        con.close()
    return home, str(db)


def _run_apply(monkeypatch, db):
    """Run apply_run with the fabricating-scorer quarantine lifted."""
    monkeypatch.setattr(ap, "FABRICATING_SCORERS", ())
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        rc = ap.apply_run(
            _TASK_CLASS, _TARGET_KIND, _TARGET_NAME, target_file="", db=db)
    assert rc == 0, f"apply_run returned {rc}"
    for line in reversed(buffer.getvalue().splitlines()):
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if isinstance(candidate, dict) and "decision" in candidate:
            return candidate
    raise AssertionError(f"no decision JSON on stdout: {buffer.getvalue()!r}")


def _report(home, candidate_id):
    path = home / "promotion-guards" / f"{candidate_id}.json"
    assert path.is_file(), f"missing guards report: {path}"
    return json.loads(path.read_text(encoding="utf-8"))


# ── Done When 1 ──────────────────────────────────────────────────────────────


def test_promote_writes_the_report_and_every_producer_record(
        tmp_path, monkeypatch):
    """A forced promote writes ⑦'s record, ⑤'s records, ⑧'s envelope, and the
    apply report; the decision stays ``promoted``."""
    home, db = _new_env(tmp_path, monkeypatch, name="promote")
    _register_probe_gate(monkeypatch, db)

    payload = _run_apply(monkeypatch, db)
    assert payload["decision"] == "promoted", payload
    candidate_id = payload["candidate_id"]

    latest = json.loads(
        (home / "oracle-integrity" / "latest.json").read_text(encoding="utf-8"))
    assert "decisions" in latest and "wrong_kind" in latest, sorted(latest)
    assert list((home / "gate-hackability").glob("*.json")), \
        "the hackability producer must write a record"
    assert list((home / "judge-validity").glob("*.json")), \
        "the measured judge lane must get its envelope"

    report = _report(home, candidate_id)
    assert {"mode", "decision_in", "decision_out", "would_change",
            "reasons", "guards"} <= set(report)
    assert report["mode"] == "shadow"
    assert report["decision_in"] == report["decision_out"] == "promoted"
    assert report["would_change"] is False


# ── Done When 2 ──────────────────────────────────────────────────────────────


def test_shadow_records_a_would_change_that_enforce_applies(tmp_path, monkeypatch):
    """A failing oracle audit is recorded in shadow and enforced on request."""
    monkeypatch.setattr(
        oi, "run_default_audit", lambda *a, **k: {"pass": False})

    home, db = _new_env(tmp_path, monkeypatch, name="shadow")
    payload = _run_apply(monkeypatch, db)
    assert payload["decision"] == "promoted", payload
    report = _report(home, payload["candidate_id"])
    assert report["decision_in"] == report["decision_out"] == "promoted"
    assert report["would_change"] is True

    enforce_home, enforce_db = _new_env(tmp_path, monkeypatch, name="enforce")
    monkeypatch.setenv("MO_PROMOTION_GUARDS", "enforce")
    payload2 = _run_apply(monkeypatch, enforce_db)
    assert payload2["decision"] == "quarantined", payload2
    report2 = _report(enforce_home, payload2["candidate_id"])
    assert report2["mode"] == "enforce"
    assert report2["decision_in"] == "promoted"
    assert report2["decision_out"] == "quarantined"


# ── Done When 3 ──────────────────────────────────────────────────────────────


def test_off_mode_runs_no_guard_and_changes_nothing(tmp_path, monkeypatch):
    """``MO_PROMOTION_GUARDS=off`` writes no guard record and keeps the
    decision; the report, when present, says so."""
    home, db = _new_env(tmp_path, monkeypatch, name="off")
    _register_probe_gate(monkeypatch, db)
    monkeypatch.setenv("MO_PROMOTION_GUARDS", "off")

    payload = _run_apply(monkeypatch, db)
    assert payload["decision"] == "promoted", payload

    assert not (home / "oracle-integrity").exists()
    assert not (home / "gate-hackability").exists()
    assert not (home / "judge-validity").exists()

    report_path = home / "promotion-guards" / f"{payload['candidate_id']}.json"
    if report_path.exists():
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["mode"] == "off"
        assert report["guards"] == {}
        assert report["decision_out"] == report["decision_in"]


# ── Done When 4 ──────────────────────────────────────────────────────────────


def test_a_raising_guard_is_recorded_and_apply_completes(tmp_path, monkeypatch):
    """A guard that raises is recorded as ``error`` and never blocks."""
    def _boom(*a, **k):
        raise RuntimeError("spec-probe boom")

    monkeypatch.setattr(oi, "run_default_audit", _boom)

    home, db = _new_env(tmp_path, monkeypatch, name="raising")
    payload = _run_apply(monkeypatch, db)
    assert payload["decision"] == "promoted", payload

    report = _report(home, payload["candidate_id"])
    entry = report["guards"].get("oracle_integrity")
    assert isinstance(entry, dict) and "error" in entry, entry
    assert "RuntimeError" in entry["error"] and "spec-probe boom" in entry["error"]
    assert report["decision_out"] == "promoted"
    assert report["would_change"] is False


def test_a_crashing_guard_scaffold_fails_open_in_shadow_closed_in_enforce(
        tmp_path, monkeypatch):
    """When instrument_guards itself raises (not one guard), shadow keeps the
    decision and records the error; enforce refuses the promote it could not
    examine."""
    from mini_ork.gates import promotion_gate

    def _broken(*a, **k):
        raise ImportError("scaffold boom")

    monkeypatch.setattr(promotion_gate, "instrument_guards", _broken)

    home, db = _new_env(tmp_path, monkeypatch, name="scaffold-shadow")
    payload = _run_apply(monkeypatch, db)
    assert payload["decision"] == "promoted", payload
    report = _report(home, payload["candidate_id"])
    assert report["mode"] == "shadow"
    assert "scaffold boom" in report["error"]
    assert report["would_change"] is False

    enforce_home, enforce_db = _new_env(tmp_path, monkeypatch, name="scaffold-enforce")
    monkeypatch.setenv("MO_PROMOTION_GUARDS", "enforce")
    payload2 = _run_apply(monkeypatch, enforce_db)
    assert payload2["decision"] == "quarantined", payload2
    report2 = _report(enforce_home, payload2["candidate_id"])
    assert report2["decision_in"] == "promoted"
    assert report2["decision_out"] == "quarantined"
    assert "promotion guards failed to run" in report2["reasons"][0]


# ── X10: a flagged audit no longer suppresses ⑤ and ⑧ ───────────────────────


def _flagged_audit_stubs(monkeypatch, hackability_result, calls):
    """Stub every guard around a flagged verifier audit, recording calls."""
    from mini_ork.gates import hackability, judge_validity
    from mini_ork.learning import verifier_audit

    def _audit(*a, **k):
        calls["audit"] = True
        return {"ok": False, "flags": ["x"]}

    def _hackability(*a, **k):
        calls["gate_hackability"] = True
        return hackability_result

    def _judge_validity(*a, **k):
        calls["judge_validity"] = True
        return {"admit": True, "reason": "lane agreement above the floor"}

    monkeypatch.setattr(verifier_audit, "audit", _audit)
    monkeypatch.setattr(hackability, "promotion_check", _hackability)
    monkeypatch.setattr(judge_validity, "promotion_check", _judge_validity)
    monkeypatch.setattr(
        judge_validity, "write_envelopes", lambda *a, **k: None)


def test_flagged_audit_shadow_still_measures_hackability_and_judge_validity(
        tmp_path, monkeypatch):
    """A flagged verifier audit quarantines ``would_change`` but must not
    suppress ⑤ and ⑧: both guards still run, both report, and shadow keeps
    the decision."""
    from mini_ork.gates import promotion_gate

    _, db = _new_env(tmp_path, monkeypatch, name="flagged-shadow")
    calls: dict[str, bool] = {}
    _flagged_audit_stubs(monkeypatch, {"max": 0.25, "over_threshold": []}, calls)

    result = promotion_gate.instrument_guards(
        db, "candidate-under-test", _TASK_CLASS, "promoted", mode="shadow")

    assert calls.get("audit"), "the flagged audit must still run"
    assert calls.get("gate_hackability"), \
        "gate hackability (5) must still run after a flagged audit"
    assert calls.get("judge_validity"), \
        "judge validity (8) must still run after a flagged audit"
    assert result["guards"]["gate_hackability"] is not None
    assert result["guards"]["judge_validity"] is not None
    assert result["decision_out"] == "promoted"
    assert result["would_change"] is True


def test_flagged_audit_enforce_quarantines_and_never_rejects(
        tmp_path, monkeypatch):
    """Under enforce, the flagged audit's quarantine comes first: ⑤ still
    measures and appends its over-threshold reason, but cannot turn the
    decision into ``rejected``."""
    from mini_ork.gates import promotion_gate

    _, db = _new_env(tmp_path, monkeypatch, name="flagged-enforce")
    calls: dict[str, bool] = {}
    _flagged_audit_stubs(
        monkeypatch,
        {"max": 0.25,
         "over_threshold": [{"gate_id": "spec-probe-gate", "hackability": 0.9}]},
        calls)

    result = promotion_gate.instrument_guards(
        db, "candidate-under-test", _TASK_CLASS, "promoted", mode="enforce")

    assert calls.get("gate_hackability"), (
        "the hackability guard must have run — its over-threshold report is "
        "what the earlier audit downgrade has to overrule")
    assert result["guards"]["gate_hackability"] is not None
    assert result["decision_out"] == "quarantined"
    assert result["decision_out"] != "rejected"
    assert any(r.startswith("gate-hackability:") for r in result["reasons"]), \
        result["reasons"]
