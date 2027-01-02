"""Unit tests for mini_ork.trace_store on the real (migrated) schema.

For each payload we write via the Python `trace_write` into a migrated DB,
then read back and assert reward_g (+ core columns) match the documented
compute_reward_g formula. No mocking, no hardcoded reward_g beyond the
formula itself. DB bootstrap uses the native ``mini_ork.stores.migrate.init_db``
(no bash twin required).
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from mini_ork import trace_store  # noqa: E402
from mini_ork.stores.migrate import init_db  # noqa: E402

PAYLOADS = [
    {"task_class": "code-fix", "status": "success", "reward_value": 1.0, "reward_anchor": 0.5, "reward_direction": "higher_is_better"},
    {"task_class": "code-fix", "status": "failure", "reward_value": 0.0, "reward_anchor": 0.5, "reward_direction": "higher_is_better"},
    {"task_class": "code-fix", "status": "success", "reward_value": 0.5, "reward_anchor": 0.5, "reward_direction": "higher_is_better"},
    {"task_class": "book-gen", "status": "success", "reward_value": 2.0, "reward_anchor": 1.0, "reward_direction": "higher_is_better"},
    {"task_class": "book-gen", "status": "success", "reward_value": 1.0, "reward_anchor": 2.0, "reward_direction": "lower_is_better"},
    {"task_class": "code-fix", "status": "success", "reward_value": 1.0, "reward_anchor": 0.0, "reward_direction": "higher_is_better"},
    {"task_class": "code-fix", "status": "success"},
    {"task_class": "eval", "status": "success", "reward_value": 3.0, "reward_anchor": 1.5, "reward_direction": "higher_is_better"},
    {"task_class": "eval", "status": "success", "reward_value": 0.2, "reward_anchor": 0.8, "reward_direction": "higher_is_better"},
]


def _init_db(home: Path) -> str:
    home.mkdir(parents=True, exist_ok=True)
    dbp = str(home / "state.db")
    rc, out, err = init_db(db=dbp, root=str(REPO))
    assert rc == 0, f"init_db failed rc={rc}\nstdout={out}\nstderr={err}"
    return dbp


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    return _init_db(tmp_path_factory.mktemp("home"))


def _reward_g(db, trace_id):
    con = sqlite3.connect(db)
    r = con.execute("SELECT reward_g FROM execution_traces WHERE trace_id=?",
                    (trace_id,)).fetchone()
    con.close()
    return r[0] if r else "MISSING"


def test_compute_reward_g_unit():
    assert trace_store.compute_reward_g(1.0, 0.5, "higher_is_better") == 1.0
    assert trace_store.compute_reward_g(0.0, 0.5, "higher_is_better") == -1.0
    assert trace_store.compute_reward_g(1.0, 2.0, "lower_is_better") == 0.5
    assert trace_store.compute_reward_g(1.0, 0.0, "higher_is_better") is None
    assert trace_store.compute_reward_g(None, 0.5, "higher_is_better") is None


def test_reward_g_matches_formula(db):
    """Stored reward_g must equal compute_reward_g applied to the payload
    (direction-normalised gain; anchor==0 or missing reward → NULL)."""
    for i, base in enumerate(PAYLOADS):
        py_p = {**base, "trace_id": f"py-{i}"}
        trace_store.trace_write(py_p, db=db)
        pg = _reward_g(db, f"py-{i}")
        expected = trace_store.compute_reward_g(
            base.get("reward_value"), base.get("reward_anchor"),
            base.get("reward_direction", "higher_is_better"))
        if expected is None:
            assert pg is None, f"payload {i}: expected NULL reward_g, got {pg}"
        else:
            assert abs(float(pg) - expected) < 1e-9, (
                f"payload {i}: expected {expected}, got {pg}")


# ── WS3: full-row shape for the exact call-site payload shapes ──────────────
# invoke_prompt.py (running / success / failure upserts) and reflect.py
# (running + success w/ duration_ms + verifier_output) write through the
# native trace_store.trace_write. These tests pin the row shape the native
# writer produces for those inputs — including the env-fallback lineage
# columns and upsert semantics.

CALL_SITE_PAYLOADS = [
    # invoke_prompt: 'running' with the payload's prompt_version_hash key (which
    # trace_write ignores — the column fills from MO_NODE_PROMPT_SHA).
    {"trace_id": "ab-invoke", "task_class": "code_fix", "status": "running",
     "prompt_version_hash": "deadbeefcafe1234"},
    # invoke_prompt: success upsert onto the same trace_id.
    {"trace_id": "ab-invoke", "status": "success"},
    # invoke_prompt: failure upsert on a fresh trace_id.
    {"trace_id": "ab-invoke-fail", "status": "failure"},
    # reflect: 'running' then success upsert with duration + verifier_output.
    {"trace_id": "ab-reflect", "task_class": "__reflect__", "status": "running"},
    {"trace_id": "ab-reflect", "task_class": "__reflect__", "status": "success",
     "duration_ms": 42000,
     "verifier_output": {"traces_analyzed": 3, "gradients_written": 2,
                         "since": 1781000000}},
]

LINEAGE_ENV = {
    "MINI_ORK_RUN_ID": "run-42",
    "MINI_ORK_TASK_RUN_ID": "task-run-7",
    "MINI_ORK_WORKFLOW_VERSION_ID": "wfv-9",
    "MO_NODE_PROMPT_SHA": "abcdef0123456789",
}


def _all_rows_by_trace_id(dbp):
    con = sqlite3.connect(dbp)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT * FROM execution_traces ORDER BY trace_id").fetchall()
    con.close()
    return {r["trace_id"]: dict(r) for r in rows}


def test_full_row_shape_call_site_payloads(tmp_path, monkeypatch):
    db = _init_db(tmp_path / "ab-home")
    for k, v in LINEAGE_ENV.items():
        monkeypatch.setenv(k, v)
    for p in CALL_SITE_PAYLOADS:
        trace_store.trace_write(json.dumps(p), db=db)
    rows = _all_rows_by_trace_id(db)

    # Three trace ids: the two ab-invoke payloads upsert onto one row.
    assert set(rows) == {"ab-invoke", "ab-invoke-fail", "ab-reflect"}

    inv = rows["ab-invoke"]
    # Upsert semantics: running → success, original task_class preserved.
    assert inv["status"] == "success"
    assert inv["task_class"] == "code_fix"
    # Lineage env fallbacks landed (not vacuously empty).
    assert inv["run_id"] == "task-run-7"
    assert inv["workflow_version_id"] == "wfv-9"
    # prompt_version_hash fills from MO_NODE_PROMPT_SHA, NOT the payload key.
    assert inv["prompt_version_hash"] == "abcdef0123456789"

    assert rows["ab-invoke-fail"]["status"] == "failure"

    ref = rows["ab-reflect"]
    assert ref["status"] == "success"
    assert ref["task_class"] == "__reflect__"
    assert ref["duration_ms"] == 42000
    assert json.loads(ref["verifier_output"])["traces_analyzed"] == 3
    assert json.loads(ref["verifier_output"])["gradients_written"] == 2


def test_roundtrip_get(db):
    tid = trace_store.trace_write(
        {"trace_id": "rt-1", "task_class": "code-fix", "status": "success",
         "reward_value": 1.0, "reward_anchor": 0.5, "reward_direction": "higher_is_better"},
        db=db)
    row = trace_store.trace_get(tid, db=db)
    assert row and row["status"] == "success" and abs(float(row["reward_g"]) - 1.0) < 1e-9


def test_objective_domain_passthrough(db):
    # objective_domain must land from the payload, not silently default to
    # code-delivery — the scoping-stamp fix (feature-partition column population).
    tid = trace_store.trace_write(
        {"trace_id": "od-1", "task_class": "book-gen", "status": "success",
         "objective_domain": "book-gen"}, db=db)
    row = trace_store.trace_get(tid, db=db)
    assert row["objective_domain"] == "book-gen"
    # unset → legacy code-delivery fallback preserved
    tid2 = trace_store.trace_write(
        {"trace_id": "od-2", "task_class": "x", "status": "success"}, db=db)
    assert trace_store.trace_get(tid2, db=db)["objective_domain"] == "code-delivery"


def test_grade_run_reward(db, tmp_path):
    # Win #3 graded bridge, FILL-ONLY since 2026-09: rubric.json {score 0-8}
    # → reward_g in [-1,+1] stamped only on traces carrying no per-node reward.
    # The old overwrite stamped one uniform value on every trace of the run,
    # zeroing within-run lane differentiation and freezing the router's
    # region/domain advantages at 0.0 (F5; see test_stage_reward_coverage_py).
    rd = tmp_path / "grade-run"; rd.mkdir()
    (rd / "rubric.json").write_text(json.dumps({"score": 6}))
    # stamped trace keeps its per-node status-map reward (failure → -1)
    trace_store.trace_write(
        {"trace_id": "gp-1", "run_id": "grade-py", "task_class": "code-fix", "status": "failure",
         "reward_value": 0.0, "reward_anchor": 0.5, "reward_direction": "higher_is_better"},
        db=db)
    # unstamped trace of the same run receives the rubric fill
    trace_store.trace_write(
        {"trace_id": "gp-2", "run_id": "grade-py", "task_class": "code-fix", "status": "success"},
        db=db)
    n = trace_store.grade_run_reward(str(rd), "grade-py", db=db)
    assert n == 1
    graded = (6 / 8 - 0.5) / 0.5   # 0.5
    assert abs(float(_reward_g(db, "gp-2")) - graded) < 1e-9
    assert abs(float(_reward_g(db, "gp-1")) - (-1.0)) < 1e-9
    # missing rubric → no-op (0 rows), leaves rewards intact
    empty = tmp_path / "no-rubric"; empty.mkdir()
    assert trace_store.grade_run_reward(str(empty), "grade-py", db=db) == 0
    assert abs(float(_reward_g(db, "gp-2")) - graded) < 1e-9
    assert abs(float(_reward_g(db, "gp-1")) - (-1.0)) < 1e-9


# ── CRUD/query/error surface (ported from the retired bash fixture) ─────────
# trace_query --status/--task-class filtering, trace_get unknown-id → None,
# and the two write error-paths (invalid JSON, MINI_ORK_DB unset). The
# fixture's trace_attach_artifact assertions are deliberately NOT ported: that
# lib function has no Python port and stays covered live by
# tests/e2e/test_e2e_trace_lifecycle.sh.

def test_query_filters(tmp_path):
    db = _init_db(tmp_path / "qhome")
    trace_store.trace_write({"trace_id": "q-1", "task_class": "unit-test", "status": "success"}, db=db)
    trace_store.trace_write({"trace_id": "q-2", "task_class": "unit-test", "status": "failure"}, db=db)
    trace_store.trace_write({"trace_id": "q-3", "task_class": "other-class", "status": "success"}, db=db)
    assert len(trace_store.trace_query(status="success", db=db)) == 2
    assert len(trace_store.trace_query(status="failure", db=db)) == 1
    assert len(trace_store.trace_query(task_class="unit-test", db=db)) == 2
    assert len(trace_store.trace_query(task_class="other-class", db=db)) == 1


def test_get_unknown_id(tmp_path):
    db = _init_db(tmp_path / "ghome")
    assert trace_store.trace_get("tr-doesnotexist", db=db) is None


def test_write_fail_closed(tmp_path, monkeypatch):
    db = _init_db(tmp_path / "ehome")
    # invalid JSON → python raises
    with pytest.raises((ValueError, TypeError)):
        trace_store.trace_write("not-valid-json", db=db)
    # MINI_ORK_DB unset → python raises RuntimeError
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    with pytest.raises(RuntimeError):
        trace_store.trace_write({"task_class": "x"})


def test_route_provenance_roundtrip(tmp_path):
    """route_source / route_explore / route_score survive a WRITE, are replaced by
    an UPSERT that states them, and are PRESERVED by a re-write that does not.

    The three-place edit hazard this covers: a column added to the INSERT list but
    omitted from ON CONFLICT would pass the insert assertions and silently drop
    provenance on every re-write — which is the common path, since trace_write is
    an UPSERT."""
    db = _init_db(tmp_path / "route-home")
    trace_store.trace_write({
        "trace_id": "tr-route", "task_class": "code-fix", "status": "success",
        "agent_version_id": "glm_lens",
        "route_source": "learned", "route_explore": True, "route_score": 0.4213,
    }, db=db)
    row = trace_store.trace_get("tr-route", db=db)
    assert row["route_source"] == "learned"
    assert row["route_explore"] == 1
    assert row["route_score"] == pytest.approx(0.4213)

    # UPSERT that states provenance overwrites it.
    trace_store.trace_write({
        "trace_id": "tr-route", "task_class": "code-fix", "status": "failure",
        "route_source": "explore", "route_explore": False, "route_score": 1.5,
    }, db=db)
    row = trace_store.trace_get("tr-route", db=db)
    assert row["route_source"] == "explore"
    assert row["route_explore"] == 0
    assert row["route_score"] == pytest.approx(1.5)

    # Re-write with no provenance leaves the recorded decision alone (COALESCE).
    trace_store.trace_write(
        {"trace_id": "tr-route", "task_class": "code-fix", "status": "success"}, db=db)
    row = trace_store.trace_get("tr-route", db=db)
    assert row["route_source"] == "explore"
    assert row["route_explore"] == 0
    assert row["route_score"] == pytest.approx(1.5)

    # route_explore=False is a real observation (0), not "unknown" (NULL).
    trace_store.trace_write({
        "trace_id": "tr-route-default", "task_class": "code-fix",
        "status": "success", "route_source": "default", "route_explore": False,
    }, db=db)
    row = trace_store.trace_get("tr-route-default", db=db)
    assert row["route_source"] == "default"
    assert row["route_explore"] == 0
    assert row["route_score"] is None


def test_route_margin_roundtrip(tmp_path):
    """route_margin survives write, is replaced by a stated UPSERT, and is
    preserved by a re-write that omits it — the same three-place hazard as the
    other route columns, asserted here for the calibration input.

    A negative margin is load-bearing, not an error: the EntroRouter recovery
    floor can lift a lane above the bandit winner, and that is exactly the
    comparison the calibration map must learn to be wrong about."""
    db = _init_db(tmp_path / "margin-home")
    trace_store.trace_write({
        "trace_id": "tr-margin", "task_class": "code-fix", "status": "success",
        "agent_version_id": "glm_lens",
        "route_source": "learned", "route_explore": False,
        "route_score": 0.4213, "route_margin": 0.1875,
    }, db=db)
    row = trace_store.trace_get("tr-margin", db=db)
    assert row["route_margin"] == pytest.approx(0.1875)

    # A stated margin overwrites, including a negative one (floor beat the winner).
    trace_store.trace_write({
        "trace_id": "tr-margin", "task_class": "code-fix", "status": "failure",
        "route_source": "learned", "route_explore": False,
        "route_score": 0.10, "route_margin": -0.3201,
    }, db=db)
    row = trace_store.trace_get("tr-margin", db=db)
    assert row["route_margin"] == pytest.approx(-0.3201)

    # Re-write with no margin leaves the recorded calibration input alone.
    trace_store.trace_write(
        {"trace_id": "tr-margin", "task_class": "code-fix", "status": "success"}, db=db)
    row = trace_store.trace_get("tr-margin", db=db)
    assert row["route_margin"] == pytest.approx(-0.3201)

    # No margin recorded is NULL, never 0.0 — 0.0 is a real dead-heat margin.
    trace_store.trace_write({
        "trace_id": "tr-margin-none", "task_class": "code-fix", "status": "success",
        "route_source": "default", "route_explore": False,
    }, db=db)
    row = trace_store.trace_get("tr-margin-none", db=db)
    assert row["route_margin"] is None

    trace_store.trace_write({
        "trace_id": "tr-margin-zero", "task_class": "code-fix", "status": "success",
        "route_source": "learned", "route_explore": False, "route_margin": 0.0,
    }, db=db)
    row = trace_store.trace_get("tr-margin-zero", db=db)
    assert row["route_margin"] == pytest.approx(0.0)


# ── schema drift: a lagging table must degrade, not kill the write ──────────
# Incident 2026-09-25: migration 0059 (predicted_error) was never applied to the
# live DB while trace_write named that column unconditionally, so EVERY trace
# write raised OperationalError and was swallowed by execute.py's best-effort
# except — the ledger froze silently for two days. The writer now drops columns
# the table lacks. These tests hold the live table one migration behind and
# assert the write still lands the columns it CAN.

def _drop_column(db: str, column: str) -> None:
    """Drop a column the way an un-applied migration leaves it. SQLite refuses to
    drop a column an index references, so drop those indexes first — migration
    0059 ships one (`idx_et_predicted_error_v59`)."""
    con = sqlite3.connect(db)
    idx = con.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='index' AND tbl_name='execution_traces'"
    ).fetchall()
    for name, sql in idx:
        if sql and column in sql:
            con.execute(f'DROP INDEX IF EXISTS "{name}"')
    con.execute(f"ALTER TABLE execution_traces DROP COLUMN {column}")
    con.commit()
    con.close()


def _has_column(db: str, column: str) -> bool:
    con = sqlite3.connect(db)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(execution_traces)")}
    finally:
        con.close()
    return column in cols


def test_write_survives_missing_predicted_error(tmp_path):
    """The 0057-present / 0059-absent state — the live DB's actual shape."""
    db = _init_db(tmp_path / "drift-59")
    _drop_column(db, "predicted_error")
    assert not _has_column(db, "predicted_error")

    tid = trace_store.trace_write({
        "trace_id": "drift-59", "task_class": "goal_loop", "status": "success",
        "route_source": "learned", "route_explore": False,
        "route_score": 0.42, "route_margin": 0.0093,
        "predicted_error": 0.31,
    }, db=db)
    assert tid == "drift-59"
    row = trace_store.trace_get("drift-59", db=db)
    assert row is not None, "the write must land, not silently vanish"
    # The columns that DO exist still carry their values.
    assert row["route_margin"] == pytest.approx(0.0093)
    assert row["route_source"] == "learned"
    assert row["status"] == "success"


def test_write_survives_table_missing_all_route_columns(tmp_path):
    """A pre-0057 table: every router column gone, including the four COALESCE
    ones. The write must still insert the baseline row."""
    db = _init_db(tmp_path / "drift-57")
    for col in ("predicted_error", "route_margin", "route_score",
                "route_explore", "route_source"):
        _drop_column(db, col)

    trace_store.trace_write({
        "trace_id": "drift-57", "task_class": "code-fix", "status": "success",
        "reward_value": 1.0, "reward_anchor": 0.5, "reward_direction": "higher_is_better",
        "route_margin": 0.5,
    }, db=db)
    row = trace_store.trace_get("drift-57", db=db)
    assert row is not None
    assert row["status"] == "success"
    assert abs(float(row["reward_g"]) - 1.0) < 1e-9


def test_upsert_still_updates_with_narrowed_table(tmp_path):
    """On a lagging table the UPSERT must still update — the conflict clause is
    built from the surviving columns, not hardcoded to a full column set."""
    db = _init_db(tmp_path / "drift-upsert")
    _drop_column(db, "predicted_error")

    trace_store.trace_write({"trace_id": "drift-up", "task_class": "code-fix",
                             "status": "running"}, db=db)
    trace_store.trace_write({
        "trace_id": "drift-up", "status": "success",
        "route_source": "learned", "route_explore": True, "route_margin": 0.25,
    }, db=db)
    row = trace_store.trace_get("drift-up", db=db)
    assert row["status"] == "success"
    assert row["route_margin"] == pytest.approx(0.25)
    assert row["route_explore"] == 1


def test_missing_table_still_raises(tmp_path):
    """Fail-open is for missing COLUMNS, not a missing TABLE: a wrong DB path is
    a real error and must not be mistaken for a schema-lagging one."""
    dbp = str(tmp_path / "empty.db")
    sqlite3.connect(dbp).close()  # file exists, no execution_traces table
    with pytest.raises(sqlite3.OperationalError):
        trace_store.trace_write({"trace_id": "x", "task_class": "y"}, db=dbp)


# ── node-scoped sidecar attribution ─────────────────────────────────────────
# The .last-llm-* sidecars are overwritten per dispatch, never consumed, so a
# node that dispatched nothing would read the PREVIOUS node's cost back as its
# own. Measured in the 2026-09-25 smoke runs: four traces per run carried the
# same $0.177876 while three of the four were `transform` nodes that never
# dispatched. The `.last-llm-node` stamp closes that window.

def _sidecar_run_dir(tmp_path, **files):
    rd = tmp_path / "rd"
    rd.mkdir(exist_ok=True)
    for name, value in files.items():
        (rd / name).write_text(value)
    return rd


def test_sidecar_read_scoped_to_dispatching_node(tmp_path, monkeypatch):
    """A node reads a sidecar only when it is the node that wrote it."""
    rd = _sidecar_run_dir(tmp_path, **{
        ".last-llm-node": "sweep",
        ".last-llm-cost": "0.177876",
    })
    monkeypatch.setenv("MINI_ORK_RUN_DIR", str(rd))
    monkeypatch.delenv("MO_DISPATCH_TIMEOUT", raising=False)

    # The dispatching node sees its own cost.
    monkeypatch.setenv("MO_NODE_ID", "sweep")
    assert trace_store._read_fresh_sidecar(".last-llm-cost") == "0.177876"
    assert trace_store.trace_write_node("code-fix")["cost_usd"] == pytest.approx(0.177876)

    # A node that dispatched nothing does not inherit it.
    monkeypatch.setenv("MO_NODE_ID", "goal_check")
    assert trace_store._read_fresh_sidecar(".last-llm-cost") is None
    assert trace_store.trace_write_node("code-fix")["cost_usd"] == 0.0


def test_sidecar_without_marker_stays_freshness_only(tmp_path, monkeypatch):
    """A writer that stamps no node (an older dispatcher, a test fixture) is
    trusted on freshness alone — the gate narrows attribution, it cannot blank
    it out."""
    rd = _sidecar_run_dir(tmp_path, **{".last-llm-lane": "GLM-5.3"})
    monkeypatch.setenv("MINI_ORK_RUN_DIR", str(rd))
    monkeypatch.setenv("MO_NODE_ID", "planner")
    monkeypatch.delenv("MO_DISPATCH_TIMEOUT", raising=False)

    assert trace_store._read_fresh_sidecar(".last-llm-lane") == "GLM-5.3"


def test_trace_write_overlays_served_lane_member(tmp_path, monkeypatch):
    """`glm,minimax` is a retry FAMILY, not a lane. The row must carry the member
    that actually served — the family string competed with its own members
    (`glm`, `minimax`) as peers in lane_domain_advantage."""
    db = _init_db(tmp_path / "lane-overlay")
    rd = _sidecar_run_dir(tmp_path, **{
        ".last-llm-node": "planner",
        ".last-llm-lane": "glm",
    })
    monkeypatch.setenv("MINI_ORK_RUN_DIR", str(rd))
    monkeypatch.setenv("MO_NODE_ID", "planner")
    monkeypatch.delenv("MO_DISPATCH_TIMEOUT", raising=False)

    trace_store.trace_write({
        "trace_id": "lane-overlay", "task_class": "framework_edit",
        "status": "success", "agent_version_id": "glm,minimax",
    }, db=db)
    assert trace_store.trace_get("lane-overlay", db=db)["agent_version_id"] == "glm"


def test_trace_write_ignores_lane_from_another_node(tmp_path, monkeypatch):
    """The overlay is node-gated too: a node that dispatched nothing keeps the
    lane its own payload named rather than the previous node's served member."""
    db = _init_db(tmp_path / "lane-overlay-gated")
    rd = _sidecar_run_dir(tmp_path, **{
        ".last-llm-node": "sweep",
        ".last-llm-lane": "glm",
    })
    monkeypatch.setenv("MINI_ORK_RUN_DIR", str(rd))
    monkeypatch.setenv("MO_NODE_ID", "goal_check")
    monkeypatch.delenv("MO_DISPATCH_TIMEOUT", raising=False)

    trace_store.trace_write({
        "trace_id": "lane-gated", "task_class": "goal_loop",
        "status": "success", "agent_version_id": "deepseek-v4-flash",
    }, db=db)
    assert trace_store.trace_get("lane-gated", db=db)["agent_version_id"] == "deepseek-v4-flash"


# ── R3/R4: a parse-error rubric stays out of reward, in BOTH shapes ─────────
#
# The rubric now has two parse-error shapes and only one of them carries a
# score. `grade_run_reward` must refuse both: a salvaged score is recorded
# evidence, `parse_error` is the caveat. And the no-score shape must be a clean
# no-op rather than a crash.


def _grade(db, rd, payload):
    """One unstamped trace plus the rubric — the shape grade_run_reward fills."""
    rd.mkdir(exist_ok=True)
    (rd / "rubric.json").write_text(json.dumps(payload))
    trace_store.trace_write(
        {"trace_id": f"pe-{rd.name}", "run_id": "pe-run", "task_class": "code-fix",
         "status": "success", "reward_anchor": 0.5,
         "reward_direction": "higher_is_better"},
        db=db)
    return trace_store.grade_run_reward(str(rd), "pe-run", db=db)


def test_r3_salvaged_parse_error_is_excluded_from_reward(db, tmp_path):
    stamped = _grade(db, tmp_path / "r3", {
        "pass": False, "parse_error": True, "score": 2,
        "salvaged_items": True, "items_salvaged": 2, "items": [],
    })
    assert stamped == 0, "a salvaged partial score must not become reward"


def test_r4_absent_score_is_a_clean_no_op(db, tmp_path):
    stamped = _grade(db, tmp_path / "r4", {
        "pass": False, "parse_error": True, "items": [],
        "parse_error_diagnostic": "no rubric at all",
    })
    assert stamped == 0


def test_r4_a_real_score_still_stamps(db, tmp_path):
    """The control that proves the exclusion is about parse_error, not scores."""
    stamped = _grade(db, tmp_path / "r4b", {"pass": True, "score": 6})
    assert stamped >= 1
